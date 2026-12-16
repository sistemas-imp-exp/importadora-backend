"""
Corrección completa de una entrada que ya tiene salidas.

El almacén a veces manda primero datos equivocados (producto, cantidades,
líneas que no iban) y para cuando llegan los buenos la entrada ya tiene ventas,
retiros de resguardo o traslados. Esta vía corrige todo junto:

1. La entrada (cabecera y líneas: cambiar, agregar o quitar).
2. Las salidas que salen de sus líneas y ya no concuerdan: pasarlas a otro lote
   (de esta entrada o de otra), ajustar sus cajas/kilos o eliminarlas.
3. Un resumen de cómo queda todo, que se confirma o se cancela.

Nada se guarda hasta confirmar: la página trabaja sobre un borrador y aquí todo
se aplica en UNA transacción. La vista previa (paso 3) corre exactamente el
mismo código y al final hace rollback, así que lo que se ve es lo que se guarda.
Si alguien registra o cambia algo de la entrada entre que se abrió la página y
se confirma, la `version` ya no coincide y se rechaza (no se guarda sobre datos
viejos).

Reglas que se sostienen al terminar:
- Ningún lote queda con más kilos salidos que los que entraron.
- Toda línea de salida es del producto de su lote; un retiro de resguardo, del
  producto de su venta.
- Un traslado sale de un lote con cámara y va a una cámara distinta; lo que
  llegó (la línea de llegada) tiene las mismas cajas/kilos que el traslado y
  hereda producto, proveedor, lote, peso por caja, costo y caducidad del origen,
  en toda la cadena de traslados.
- Queda bitácora (`CorreccionEntrada` + `EdicionEntrada`) con el motivo, y se
  avisa a Cartera de lo que ya había revisado.

Permiso: área de Inventario con escritura y área de Supervisor de Inventario
(INVSUP), o superusuario (ver `puede_corregir`).
"""
import hashlib
import json
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from django.db import transaction
from django.db.models import Count, Prefetch
from rest_framework import serializers

from security.permissions import AREA_INVENTARIO, AREA_SUPERVISOR_INVENTARIO, tiene_area

from .auditoria import (
    ETIQUETAS_BITACORA,
    EdicionInvalida,
    _llegadas_por_traslado,
    referencia_entrada,
    registrar_cambios,
    tomar_snapshot,
)
from .models import (
    CorreccionEntrada,
    EdicionEntrada,
    Entrada,
    EntradaDetalle,
    LoteGeneral,
    Salida,
    SalidaDetalle,
    kilos_salidos,
)

KG = Decimal('0.001')
PESOS = Decimal('0.01')

# Lo que un lote trasladado hereda de su origen (ver MovimientoCamaraCrearSerializer.create).
CAMPOS_HEREDADOS = [
    'producto_id', 'proveedor_origen_id', 'lote_proveedor', 'peso_por_caja',
    'costo_por_kilo', 'precio_venta_planeado', 'fecha_caducidad',
]


ETIQUETAS_HEREDADOS = {
    'producto_id': 'Producto', 'proveedor_origen_id': 'Proveedor', 'lote_proveedor': 'Lote proveedor',
    'peso_por_caja': 'Kg por caja', 'costo_por_kilo': 'Costo por kilo',
    'precio_venta_planeado': 'Precio de venta planeado', 'fecha_caducidad': 'Caducidad',
}


class ConflictoVersion(EdicionInvalida):
    """La entrada o sus salidas cambiaron desde que se abrió la corrección."""


def puede_corregir(usuario) -> bool:
    return bool(usuario and usuario.is_authenticated) and (
        usuario.is_superuser
        or (tiene_area(usuario, AREA_INVENTARIO, escritura=True)
            and tiene_area(usuario, AREA_SUPERVISOR_INVENTARIO, escritura=True))
    )


# ---------------------------------------------------------------------------
# Lectura: la entrada, lo que depende de ella y su versión
# ---------------------------------------------------------------------------

def _kg(valor) -> str:
    return format(Decimal(valor).quantize(KG), 'f')


def _nombre_producto(producto) -> str:
    return f"{producto.talla} {producto.tipo}".strip()


def _tipo(linea) -> str:
    if getattr(linea, 'movimiento_camara', None) is not None:
        return 'traslado'
    return 'retiro' if linea.salida.folio_retiro else 'venta'


def _referencia_salida(linea) -> str:
    from .api_serializers import folio_visible_traslado
    salida = linea.salida
    if salida.folio_retiro:
        return f"{salida.folio_retiro}" + (f" (folio {salida.folio_de_salida})" if salida.folio_de_salida else '')
    if getattr(linea, 'movimiento_camara', None) is not None:
        folio = folio_visible_traslado(salida.folio_de_salida)
        return f"Traslado {folio}" if folio else 'Traslado sin folio'
    return salida.referencia


def _dependientes_qs(filtro):
    return (
        SalidaDetalle.objects.filter(**filtro)
        .select_related(
            'salida__cliente', 'producto', 'entrada_detalle', 'retiro_de__producto', 'retiro_de__salida',
            'movimiento_camara__camara_destino', 'movimiento_camara__entrada_detalle_destino',
        )
        .order_by('salida__fecha', 'id')
    )


def _serializar_dependientes(lineas):
    from cartera.models import AplicacionPago, VerificacionVenta

    salidas = {l.salida_id for l in lineas}
    lineas_por_salida = dict(
        SalidaDetalle.objects.filter(salida_id__in=salidas).values('salida_id')
        .annotate(n=Count('id')).values_list('salida_id', 'n')
    )
    con_pagos = set(AplicacionPago.objects.filter(salida_id__in=salidas).values_list('salida_id', flat=True))
    revisadas = set(VerificacionVenta.objects.filter(salida_detalle__in=lineas).values_list('salida_detalle_id', flat=True))
    con_retiros = set(SalidaDetalle.objects.filter(retiro_de__in=lineas).values_list('retiro_de_id', flat=True))
    destinos = [l.movimiento_camara.entrada_detalle_destino_id for l in lineas if _tipo(l) == 'traslado']
    consumo_destino = dict(
        EntradaDetalle.objects.filter(id__in=destinos).annotate(k=kilos_salidos()).values_list('id', 'k')
    )

    resultado = []
    for l in lineas:
        salida = l.salida
        mov = l.movimiento_camara if _tipo(l) == 'traslado' else None
        resultado.append({
            'id': l.id,
            'salida_id': salida.id,
            'tipo': _tipo(l),
            'referencia': _referencia_salida(l),
            'cliente': salida.cliente.nombre if salida.cliente_id else None,
            'fecha': salida.fecha.isoformat(),
            'notas': salida.notas,
            'lote_id': l.entrada_detalle_id,
            'producto': {'id': l.producto_id, 'nombre': _nombre_producto(l.producto)},
            'cajas': l.cajas,
            'total_kilos': _kg(l.total_kilos),
            'kilos_resguardo': _kg(l.kilos_resguardo),
            'precio_x_kilo': None if l.precio_x_kilo is None else str(l.precio_x_kilo),
            'total_venta': None if l.total_venta is None else str(l.total_venta),
            'lineas_en_salida': lineas_por_salida.get(salida.id, 1),
            'con_pagos': salida.id in con_pagos,
            'revisada_cartera': l.id in revisadas,
            'tiene_retiros': l.id in con_retiros,
            'retiro_de': None if not l.retiro_de_id else {
                'producto_id': l.retiro_de.producto_id,
                'producto': _nombre_producto(l.retiro_de.producto),
                'venta': l.retiro_de.salida.referencia,
            },
            'traslado': None if mov is None else {
                'movimiento_id': mov.id,
                'camara_destino_id': mov.camara_destino_id,
                'camara_destino': mov.camara_destino.nombre,
                'destino_id': mov.entrada_detalle_destino_id,
                'destino_kilos_salidos': _kg(consumo_destino.get(mov.entrada_detalle_destino_id, 0)),
            },
        })
    return resultado


def _entrada_con_consumo(entrada_id):
    return (
        Entrada.objects.select_related('creado_por', 'empresa')
        .prefetch_related(Prefetch('detalles', queryset=EntradaDetalle.objects.con_consumo().order_by('id')))
        .get(pk=entrada_id)
    )


def estado(entrada_id) -> dict:
    """La entrada, sus salidas/retiros/traslados y la versión de ese estado."""
    from .api_serializers import EntradaSerializer

    entrada = _entrada_con_consumo(entrada_id)
    if entrada.es_traslado:
        raise EdicionInvalida('Es la llegada de un traslado: se corrige desde la entrada de origen.')
    datos_entrada = EntradaSerializer(entrada).data
    dependientes = _serializar_dependientes(list(_dependientes_qs({'entrada_detalle__entrada': entrada})))
    huella = {k: v for k, v in datos_entrada.items() if k != 'editado'}
    version = hashlib.sha1(
        json.dumps({'entrada': huella, 'dependientes': dependientes}, sort_keys=True, default=str).encode()
    ).hexdigest()
    return {'entrada': datos_entrada, 'dependientes': dependientes, 'version': version}


# ---------------------------------------------------------------------------
# Escritura: vista previa (rollback) o confirmación
# ---------------------------------------------------------------------------

def _decimal(valor, campo, minimo=None) -> Decimal:
    try:
        numero = Decimal(str(valor)).quantize(KG)
    except (InvalidOperation, TypeError, ValueError):
        raise EdicionInvalida(f'{campo}: no es un número válido.')
    if minimo is not None and numero < minimo:
        raise EdicionInvalida(f'{campo}: debe ser mayor o igual a {minimo}.')
    return numero


def _desc_lote(lote) -> str:
    camara = lote.camara.nombre if lote.camara_id else 'venta directa'
    partes = [_nombre_producto(lote.producto)]
    if lote.lote_proveedor:
        partes.append(f"lote {lote.lote_proveedor}")
    partes.append(camara)
    return ' · '.join(partes)


def _desc_salida(linea, lote) -> str:
    return f"{_nombre_producto(linea.producto)} · {_desc_lote(lote) if lote else 'sin lote'} · {linea.cajas} cj · {_kg(linea.total_kilos)} kg"


class _Correccion:
    """Una corrección en curso: se arma y valida dentro de la transacción."""

    def __init__(self, entrada, datos, usuario, motivo, contexto, registro):
        self.entrada = entrada
        self.registro = registro      # CorreccionEntrada a la que se liga la bitácora
        self.datos = datos
        self.usuario = usuario
        self.motivo = motivo
        self.contexto = contexto
        self.registros = []           # EdicionEntrada de salidas y llegadas
        self.resumen_salidas = []
        self.resumen_cadena = []
        self.avisos = []
        self.revisiones = {}          # salida_id -> (salida, revisiones de Cartera previas)
        self.salidas_tocadas = {}     # salida_id -> Salida
        self.lotes_a_revisar = {}     # id -> EntradaDetalle (existencias al final)
        self.existencias_antes = {}

    # -- utilidades -------------------------------------------------------
    def _recordar_revision(self, salida):
        from cartera.avisos import revisiones_de
        if salida.id not in self.revisiones:
            self.revisiones[salida.id] = (salida, revisiones_de(salida))
        self.salidas_tocadas[salida.id] = salida

    def _consumo(self, ids):
        return dict(EntradaDetalle.objects.filter(id__in=ids).annotate(k=kilos_salidos()).values_list('id', 'k'))

    def _registro(self, campo, linea_ref, antes, despues, lote=None):
        self.registros.append(EdicionEntrada(
            entrada=self.entrada,
            entrada_detalle=lote if lote is not None and lote.entrada_id == self.entrada.id else None,
            entrada_referencia=referencia_entrada(self.entrada),
            linea_referencia=linea_ref[:200],
            campo=campo, valor_anterior=antes, valor_nuevo=despues,
            motivo=self.motivo[:200], editado_por=self.usuario, correccion=self.registro,
        ))

    # -- pasos ------------------------------------------------------------
    def ejecutar(self):
        from .api_serializers import EntradaSerializer

        entrada = self.entrada
        payload = {
            'fecha': self.datos.get('fecha'),
            'empresa_id': self.datos.get('empresa_id'),
            'es_internacional': self.datos.get('es_internacional', False),
            'detalles': self.datos.get('detalles') or [],
        }
        serializer = EntradaSerializer(entrada, data=payload, context={**self.contexto, 'correccion': True})
        serializer.is_valid(raise_exception=True)
        validado = serializer.validated_data

        existentes = {
            d.id: d for d in EntradaDetalle.objects.filter(entrada=entrada)
            .select_related('producto', 'camara', 'lote_general').order_by('id')
        }
        ids = [item.get('id') for item in validado['detalles'] if item.get('id')]
        if len(ids) != len(set(ids)):
            raise EdicionInvalida('Una línea de la entrada viene repetida.')
        for linea_id in ids:
            if linea_id not in existentes:
                raise EdicionInvalida(f'La línea {linea_id} no pertenece a esta entrada.')
        quitadas = set(existentes) - set(ids)

        dependientes = {d.id: d for d in _dependientes_qs({'entrada_detalle__entrada': entrada})}
        plan = self._leer_plan(dependientes)

        consumo = self._consumo(list(existentes))
        for d in existentes.values():
            self.existencias_antes[d.id] = d.total_kilos - consumo.get(d.id, 0)

        snapshot = tomar_snapshot(entrada)
        empresa_antes = entrada.empresa_id
        costos_antes = {d.id: d.costo_por_kilo for d in existentes.values()}

        # 1. Cabecera y líneas de la entrada.
        for campo in ('fecha', 'empresa', 'es_internacional'):
            setattr(entrada, campo, validado[campo])
        entrada.save()

        lineas = []  # en el orden del payload: los cambios de salidas las citan por índice
        for item in validado['detalles']:
            item = dict(item)
            linea_id = item.pop('id', None)
            if linea_id:
                linea = existentes[linea_id]
                for campo, valor in item.items():
                    setattr(linea, campo, valor)
                if linea.camara_id is None:
                    linea.lote_general = None  # venta directa: no lleva recibo de cámara
                linea.save()
            else:
                linea = EntradaDetalle.objects.create(entrada=entrada, **item)
            lineas.append(linea)
            self.lotes_a_revisar[linea.id] = linea
        self._revisar_recibos(lineas)

        # 2. Salidas, retiros y traslados.
        for dep_id, dep in dependientes.items():
            self._aplicar_dependiente(dep, plan.get(dep_id), lineas, quitadas, existentes)

        # 3. Líneas quitadas (ya sin salidas).
        if SalidaDetalle.objects.filter(entrada_detalle_id__in=quitadas).exists():
            raise EdicionInvalida('Una línea que quitaste todavía tiene salidas: pásalas a otro lote o elimínalas.')
        recibos = {existentes[i].lote_general_id for i in quitadas if existentes[i].lote_general_id}
        EntradaDetalle.objects.filter(id__in=quitadas).delete()
        LoteGeneral.objects.filter(id__in=recibos, entradas_detalle__isnull=True).delete()
        for i in quitadas:
            self.lotes_a_revisar.pop(i, None)

        # 4. Lo trasladado hereda los datos de su lote, en toda la cadena.
        self._propagar_cadena()

        # 5. Salidas que se quedaron sin líneas.
        for salida in list(self.salidas_tocadas.values()):
            if not SalidaDetalle.objects.filter(salida_id=salida.id).exists():
                from cartera.models import AplicacionPago
                if AplicacionPago.objects.filter(salida_id=salida.id).exists():
                    self.avisos.append(
                        f'{salida.referencia} se queda sin líneas y se borra: sus pagos aplicados regresan a lo más antiguo del cliente.'
                    )
                Salida.objects.filter(id=salida.id).delete()
                salida.eliminada_en_correccion = True

        # 6. Existencias: ningún lote con más salidas que entradas.
        existencias = self._revisar_existencias()

        # 7. Bitácora y avisos.
        registros_entrada = registrar_cambios(
            entrada, snapshot, self.usuario, motivo=self.motivo[:200], correccion=self.registro,
        )
        if not registros_entrada and not self.registros:
            raise EdicionInvalida('No hay cambios que guardar.')
        # Una línea quitada o un traslado eliminado ya no existen: su fila conserva la descripción en texto.
        vivas = set(EntradaDetalle.objects.filter(
            id__in={r.entrada_detalle_id for r in self.registros if r.entrada_detalle_id}
        ).values_list('id', flat=True))
        for r in self.registros:
            if r.entrada_detalle_id and r.entrada_detalle_id not in vivas:
                r.entrada_detalle = None
        EdicionEntrada.objects.bulk_create(self.registros)
        self._avisos_fecha(validado['fecha'])

        cambio_costo = any(
            l.id in costos_antes and costos_antes[l.id] != l.costo_por_kilo for l in lineas
        )
        resumen = {
            'entrada': [
                {
                    'linea': r.linea_referencia, 'campo': r.campo,
                    'etiqueta': ETIQUETAS_BITACORA.get(r.campo, r.campo),
                    'antes': r.valor_anterior, 'despues': r.valor_nuevo,
                }
                for r in registros_entrada
            ],
            'salidas': self.resumen_salidas,
            'cadena': self.resumen_cadena,
            'existencias': existencias,
            'avisos': self.avisos,
            'cambio_costo': cambio_costo,
            'cambio_empresa': empresa_antes != entrada.empresa_id,
        }
        return resumen, registros_entrada

    def _leer_plan(self, dependientes):
        plan = {}
        for cambio in self.datos.get('salidas') or []:
            try:
                dep_id = int(cambio.get('id'))
            except (TypeError, ValueError):
                raise EdicionInvalida('Cada cambio de salida debe traer el id de su línea.')
            if dep_id not in dependientes:
                raise EdicionInvalida(f'La línea de salida {dep_id} no sale de esta entrada.')
            accion = cambio.get('accion')
            if accion == 'eliminar':
                plan[dep_id] = {'accion': 'eliminar'}
            elif accion == 'editar':
                lote = cambio.get('lote') or {}
                if 'linea' in lote:
                    ref = ('linea', int(lote['linea']))
                elif 'id' in lote:
                    ref = ('id', int(lote['id']))
                else:
                    raise EdicionInvalida('Indica a qué lote pasa la salida.')
                cajas = cambio.get('cajas')
                if cajas is None or int(cajas) < 0:
                    raise EdicionInvalida('Las cajas de una salida no pueden ser negativas.')
                plan[dep_id] = {
                    'accion': 'editar', 'lote': ref, 'cajas': int(cajas),
                    'total_kilos': _decimal(cambio.get('total_kilos'), 'Kilos de la salida', minimo=KG),
                }
            else:
                raise EdicionInvalida('La acción de una salida debe ser "editar" o "eliminar".')
        return plan

    def _revisar_recibos(self, lineas):
        """Un recibo (IMP) agrupa líneas de una sola cámara; si todas se mueven juntas, el recibo se mueve con ellas."""
        for lote_general_id in {l.lote_general_id for l in lineas if l.lote_general_id}:
            recibo = LoteGeneral.objects.select_for_update().get(pk=lote_general_id)
            camaras = set(recibo.entradas_detalle.values_list('camara_id', flat=True))
            if len(camaras) > 1:
                raise EdicionInvalida(
                    f'El recibo {recibo.codigo} quedaría con líneas en distintas cámaras. Deja esas líneas en la '
                    f'misma cámara o cambia su recibo con "Recibo, lote y caducidad" antes de corregir.'
                )
            camara = camaras.pop()
            if camara != recibo.camara_id:
                recibo.camara_id = camara
                recibo.save(update_fields=['camara', 'modificado'])

    def _lote_destino(self, ref, lineas, quitadas):
        tipo, valor = ref
        if tipo == 'linea':
            if not 0 <= valor < len(lineas):
                raise EdicionInvalida('Una salida apunta a una línea de la entrada que no existe.')
            return lineas[valor]
        if valor in quitadas:
            raise EdicionInvalida('Una salida apunta a una línea que quitaste de la entrada.')
        for linea in lineas:
            if linea.id == valor:
                return linea
        try:
            lote = EntradaDetalle.objects.select_for_update(of=('self',)).select_related(
                'producto', 'camara', 'entrada',
            ).get(pk=valor)
        except EntradaDetalle.DoesNotExist:
            raise EdicionInvalida(f'El lote {valor} no existe.')
        if lote.id not in self.existencias_antes:
            self.existencias_antes[lote.id] = lote.kilos_disponibles
        self.lotes_a_revisar[lote.id] = lote
        return lote

    def _aplicar_dependiente(self, dep, cambio, lineas, quitadas, existentes):
        antes_lote = existentes.get(dep.entrada_detalle_id)
        antes = _desc_salida(dep, antes_lote) if antes_lote else ''
        referencia = _referencia_salida(dep)
        cliente = dep.salida.cliente.nombre if dep.salida.cliente_id else ''
        tipo = _tipo(dep)
        etiqueta = f"{referencia}{' · ' + cliente if cliente else ''}"
        self._recordar_revision(dep.salida)

        if cambio and cambio['accion'] == 'eliminar':
            self._eliminar_dependiente(dep, tipo)
            self._registro('salida_eliminada', etiqueta, antes, '', antes_lote)
            self.resumen_salidas.append({
                'id': dep.id, 'referencia': referencia, 'tipo': tipo, 'cliente': cliente,
                'fecha': dep.salida.fecha.isoformat(), 'accion': 'eliminada', 'antes': antes, 'despues': '',
            })
            return

        if cambio:
            lote = self._lote_destino(cambio['lote'], lineas, quitadas)
            cajas, kilos = cambio['cajas'], cambio['total_kilos']
        else:
            if dep.entrada_detalle_id in quitadas:
                raise EdicionInvalida(
                    f'{etiqueta} sale de una línea que quitaste de la entrada: pásala a otro lote o elimínala.'
                )
            lote = next(l for l in lineas if l.id == dep.entrada_detalle_id)
            cajas, kilos = dep.cajas, dep.total_kilos

        if dep.kilos_resguardo > kilos:
            raise EdicionInvalida(f'{etiqueta}: no puede quedar con menos kilos que lo que tiene en resguardo.')
        if dep.retiro_de_id and lote.producto_id != dep.retiro_de.producto_id:
            raise EdicionInvalida(
                f'{etiqueta} entrega {_nombre_producto(dep.retiro_de.producto)} del resguardo de '
                f'{dep.retiro_de.salida.referencia}: debe salir de un lote de ese producto (pásala a otro lote o elimínala).'
            )
        mov = dep.movimiento_camara if tipo == 'traslado' else None
        if mov is not None:
            if lote.camara_id is None:
                raise EdicionInvalida(f'{etiqueta}: un traslado no puede salir de un lote de venta directa (sin cámara).')
            if lote.camara_id == mov.camara_destino_id:
                raise EdicionInvalida(f'{etiqueta}: el lote ya está en {mov.camara_destino.nombre}, la cámara a la que se trasladó.')

        kilos_antes = dep.total_kilos
        dep.entrada_detalle = lote
        dep.producto_id = lote.producto_id
        dep.camara_id = lote.camara_id
        dep.cajas = cajas
        dep.total_kilos = kilos
        if dep.precio_x_kilo is not None and kilos != kilos_antes:
            dep.total_venta = (kilos * dep.precio_x_kilo).quantize(PESOS, rounding=ROUND_HALF_UP)
        dep.factura_proveedor = EntradaDetalle.objects.select_related(
            'entrada', 'movimiento_camara_como_destino__entrada_detalle_origen__entrada',
        ).get(pk=lote.pk).documento_origen['factura']
        dep.save()

        if mov is not None:
            mov.entrada_detalle_origen = lote
            mov.camara_origen_id = lote.camara_id
            mov.cajas = cajas
            mov.save()
            destino = mov.entrada_detalle_destino
            destino.cajas = cajas
            destino.total_kilos = kilos
            destino.save()
            self.lotes_a_revisar[destino.id] = destino
            if destino.id not in self.existencias_antes:
                self.existencias_antes[destino.id] = None  # se informa solo el después

        despues = _desc_salida(dep, lote)
        if despues != antes:
            self._registro('salida_corregida', etiqueta, antes, despues, lote)
            self.resumen_salidas.append({
                'id': dep.id, 'referencia': referencia, 'tipo': tipo, 'cliente': cliente,
                'fecha': dep.salida.fecha.isoformat(), 'accion': 'corregida', 'antes': antes, 'despues': despues,
            })

    def _eliminar_dependiente(self, dep, tipo):
        nombre = _referencia_salida(dep)
        if SalidaDetalle.objects.filter(retiro_de=dep).exists():
            raise EdicionInvalida(f'{nombre}: ya tiene entregas de resguardo; cancélalas primero en Resguardos.')
        if tipo == 'traslado':
            mov = dep.movimiento_camara
            destino = mov.entrada_detalle_destino
            if SalidaDetalle.objects.filter(entrada_detalle=destino).exists():
                raise EdicionInvalida(
                    f'{nombre}: lo que llegó a {mov.camara_destino.nombre} ya tiene salidas o traslados; '
                    f'no se puede eliminar el traslado (ajústalo o pásalo a otro lote).'
                )
            entrada_destino_id = destino.entrada_id
            recibo_id = destino.lote_general_id
            mov.delete()
            destino.delete()
            Entrada.objects.filter(id=entrada_destino_id, detalles__isnull=True).delete()
            if recibo_id:
                LoteGeneral.objects.filter(id=recibo_id, entradas_detalle__isnull=True).delete()
        dep.delete()

    def _propagar_cadena(self):
        """
        Lo que llegó por traslado hereda los datos de su lote (producto, proveedor,
        lote, peso por caja, costo, caducidad) y la empresa, en toda la cadena; sus
        salidas siguen al producto.
        """
        # Primero las líneas de esta entrada (raíz de su cadena); después los lotes
        # de otras entradas que recibieron un traslado reasignado.
        origenes = sorted(self.lotes_a_revisar.values(), key=lambda l: l.entrada_id != self.entrada.id)
        for origen in origenes:
            origen.refresh_from_db()
            llegadas = _llegadas_por_traslado([origen.id])
            if not llegadas:
                continue
            valores = {campo: getattr(origen, campo) for campo in CAMPOS_HEREDADOS}
            for llegada in EntradaDetalle.objects.filter(id__in=llegadas).select_related('producto', 'camara', 'entrada'):
                cambios = [c for c in CAMPOS_HEREDADOS if getattr(llegada, c) != valores[c]]
                if cambios:
                    antes = _desc_lote(llegada)
                    for campo in cambios:
                        setattr(llegada, campo, valores[campo])
                    llegada.save()
                    llegada.refresh_from_db()
                    self.resumen_cadena.append({
                        'lote': antes, 'camara': llegada.camara.nombre if llegada.camara_id else '',
                        'campos': [ETIQUETAS_HEREDADOS[c] for c in cambios],
                    })
                    self._registro(
                        'llegada_actualizada', f"Llegada por traslado a {llegada.camara.nombre if llegada.camara_id else ''}",
                        antes, _desc_lote(llegada), llegada,
                    )
                if self.entrada.empresa_id and llegada.entrada.empresa_id != self.entrada.empresa_id and origen.entrada_id == self.entrada.id:
                    Entrada.objects.filter(id=llegada.entrada_id).update(empresa_id=self.entrada.empresa_id)
                # Sus salidas son del producto del lote.
                for linea in _dependientes_qs({'entrada_detalle': llegada}).exclude(producto_id=llegada.producto_id):
                    if linea.retiro_de_id and linea.retiro_de.producto_id != llegada.producto_id:
                        raise EdicionInvalida(
                            f'{_referencia_salida(linea)} entrega {_nombre_producto(linea.retiro_de.producto)} '
                            f'desde un lote trasladado que cambiaría de producto: corrígela primero en Resguardos.'
                        )
                    self._recordar_revision(linea.salida)
                    antes = _desc_salida(linea, llegada)
                    linea.producto_id = llegada.producto_id
                    linea.save(update_fields=['producto', 'modificado'])
                    linea.refresh_from_db()
                    self._registro('salida_corregida', _referencia_salida(linea), antes, _desc_salida(linea, llegada), llegada)
                    self.resumen_salidas.append({
                        'id': linea.id, 'referencia': _referencia_salida(linea), 'tipo': _tipo(linea),
                        'cliente': linea.salida.cliente.nombre if linea.salida.cliente_id else '',
                        'fecha': linea.salida.fecha.isoformat(), 'accion': 'producto_en_cadena',
                        'antes': antes, 'despues': _desc_salida(linea, llegada),
                    })

    def _revisar_existencias(self):
        ids = list(self.lotes_a_revisar)
        consumo = self._consumo(ids)
        resultado = []
        for lote in EntradaDetalle.objects.filter(id__in=ids).select_related('producto', 'camara').order_by('id'):
            disponible = lote.total_kilos - consumo.get(lote.id, 0)
            if disponible < 0:
                raise EdicionInvalida(
                    f'El lote {_desc_lote(lote)} quedaría con {_kg(-disponible)} kg salidos de más '
                    f'(entraron {_kg(lote.total_kilos)} kg). Ajusta las cantidades o pasa salidas a otro lote.'
                )
            antes = self.existencias_antes.get(lote.id)
            resultado.append({
                'lote_id': lote.id, 'lote': _desc_lote(lote), 'de_esta_entrada': lote.entrada_id == self.entrada.id,
                'antes': None if antes is None else _kg(antes), 'despues': _kg(disponible),
                'total_kilos': _kg(lote.total_kilos),
            })
        return resultado

    def _avisos_fecha(self, fecha):
        anteriores = [
            s for s in self.salidas_tocadas.values()
            if not getattr(s, 'eliminada_en_correccion', False) and s.fecha < fecha
        ]
        for salida in anteriores:
            self.avisos.append(f'{salida.referencia} ({salida.fecha:%d/%m/%Y}) es anterior a la nueva fecha de la entrada.')

    def avisar_cartera(self, resumen):
        from cartera.avisos import avisar_correccion
        from notificaciones.servicio import notificar
        from security.permissions import AREA_CARTERA

        for salida, revisiones in self.revisiones.values():
            eliminada = getattr(salida, 'eliminada_en_correccion', False)
            if not eliminada:
                salida.refresh_from_db()
            avisar_correccion(salida, revisiones, self.usuario, eliminada=eliminada)

        con_ventas = any(s.cliente_id for s, _ in self.revisiones.values())
        if con_ventas and (resumen['cambio_costo'] or resumen['cambio_empresa']):
            que = ' y '.join(t for t, si in (('el costo', resumen['cambio_costo']), ('la empresa', resumen['cambio_empresa'])) if si)
            notificar(
                AREA_INVENTARIO, AREA_CARTERA, 'entrada_corregida',
                f'Inventario corrigió {que} de la entrada #{self.entrada.id}',
                f'{referencia_entrada(self.entrada)}. Motivo: {self.motivo}. Revisa la utilidad de sus ventas.',
                '/cartera/utilidad', self.usuario,
            )


def corregir(entrada_id, datos, usuario, confirmar, contexto=None) -> dict:
    """
    Aplica la corrección. Con `confirmar=False` es la vista previa: hace todo,
    devuelve el resumen y deshace la transacción.
    """
    motivo = (datos.get('motivo') or '').strip()
    if confirmar and not motivo:
        raise EdicionInvalida('Escribe el motivo de la corrección.')

    with transaction.atomic():
        entrada = Entrada.objects.select_for_update().get(pk=entrada_id)
        list(EntradaDetalle.objects.select_for_update().filter(entrada=entrada).values_list('id', flat=True))
        list(
            SalidaDetalle.objects.select_for_update().filter(entrada_detalle__entrada=entrada).values_list('id', flat=True)
        )
        actual = estado(entrada_id)
        if datos.get('version') != actual['version']:
            raise ConflictoVersion(
                'La entrada o sus salidas cambiaron mientras corregías (alguien registró o editó algo). '
                'Vuelve a abrir la corrección para trabajar con los datos al día.'
            )
        entrada.refresh_from_db()

        registro = CorreccionEntrada.objects.create(
            entrada=entrada, entrada_referencia=referencia_entrada(entrada),
            motivo=(motivo or 'Vista previa')[:200], usuario=usuario,
        )
        correccion = _Correccion(entrada, datos, usuario, motivo or 'Vista previa', contexto or {}, registro)
        resumen, _ = correccion.ejecutar()

        if not confirmar:
            transaction.set_rollback(True)
            return resumen

        registro.entrada_referencia = referencia_entrada(entrada)
        registro.resumen = resumen
        registro.save(update_fields=['entrada_referencia', 'resumen'])
        correccion.avisar_cartera(resumen)
        return {**resumen, 'correccion_id': registro.id}


def validar_datos_basicos(datos):
    if not isinstance(datos, dict):
        raise serializers.ValidationError({'detail': 'Cuerpo inválido.'})
    if not isinstance(datos.get('detalles'), list) or not datos['detalles']:
        raise serializers.ValidationError({'detalles': 'Debe incluir al menos una línea.'})
