"""
Edición restringida de entradas ya "cerradas" (con salidas registradas).

Una entrada que ya tuvo salidas no se puede editar por el camino normal: sus
cantidades sostienen el cálculo de existencias y las salidas ya emitidas. Pero
sí hay datos que se capturan mal y deben poder corregirse sin tocar esa
contabilidad — el número de factura, el lote del proveedor, la caducidad. Este
módulo define exactamente cuáles son y deja rastro de cada cambio en
`EdicionEntrada`.

Deliberadamente FUERA de la lista: cajas, total_kilos, peso_por_caja, producto,
camara, costo_por_kilo, fecha y proveedor. Todos alteran existencias, valuación
o trazabilidad ya consumida por documentos posteriores.

Factura y pedimento son de cada línea (una entrada puede traer varios
proveedores); la cabecera ya no tiene campos corregibles por esta vía.
"""
from django.db import transaction

from .models import EdicionEntrada, Entrada, EntradaDetalle, LoteGeneral

# campo -> etiqueta legible (la usa el front para nombrar la columna)
CAMPOS_ENTRADA = {}

CAMPOS_DETALLE = {
    'factura': 'Factura',
    'pedimento': 'Pedimento',
    'lote_proveedor': 'Lote proveedor',
    'precio_venta_planeado': 'Precio de venta planeado',
    'fecha_caducidad': 'Caducidad',
    'observaciones': 'Observaciones',
}

CAMPOS_MAYUSCULAS = {'factura', 'pedimento', 'lote_proveedor', 'observaciones'}

# ---------------------------------------------------------------------------
# Bitácora de las ediciones normales (módulo de Inventario)
#
# Lo de arriba es la vía restringida de superusuario. Esto de aquí registra las
# ediciones que sí se permiten por el camino normal — entradas que todavía no
# tienen salidas — para que Auditoría de entradas muestre TODO lo que se movió,
# no solo las correcciones del admin.
# ---------------------------------------------------------------------------

CAMPOS_CABECERA_BITACORA = {
    'fecha': 'Fecha',
    'empresa': 'Empresa',
    'es_internacional': 'Tipo de entrada',
}

CAMPOS_LINEA_BITACORA = {
    'proveedor_origen': 'Proveedor',
    'factura': 'Factura',
    'pedimento': 'Pedimento',
    'producto': 'Producto',
    'lote_proveedor': 'Lote proveedor',
    'camara': 'Cámara',
    'cajas': 'Cajas',
    'peso_por_caja': 'Kg por caja',
    'total_kilos': 'Total kilos',
    'costo_por_kilo': 'Costo por kilo',
    'precio_venta_planeado': 'Precio de venta planeado',
    'fecha_caducidad': 'Caducidad',
    'observaciones': 'Observaciones',
}

ETIQUETAS_BITACORA = {
    **CAMPOS_CABECERA_BITACORA,
    **CAMPOS_LINEA_BITACORA,
    # Registros de cuando proveedor, factura y pedimento eran de la cabecera.
    'proveedor': 'Proveedor',
    'factura': 'Factura',
    'pedimento': 'Pedimento',
    'recibo_ingreso': 'Recibo ingreso',
    'linea_agregada': 'Línea agregada',
    'linea_eliminada': 'Línea eliminada',
    'entrada_eliminada': 'Entrada eliminada',
    # Corrección completa de una entrada con salidas (inventario/correccion_entradas.py).
    'salida_corregida': 'Salida corregida',
    'salida_eliminada': 'Salida eliminada',
    'llegada_actualizada': 'Lote trasladado actualizado',
}

MOTIVO_INVENTARIO = 'Edición desde el módulo de Inventario'
MOTIVO_ELIMINACION = 'Eliminación desde el módulo de Inventario'
MOTIVO_RECIBO = 'Recibo de ingreso capturado después de la entrada'
MOTIVO_DATOS_LOTE = 'Lote o caducidad capturados después de la entrada'


def proveedores_de(entrada: Entrada) -> str:
    """Proveedores de las líneas de la entrada, sin repetir: "ACUAMAYA, CAMANICA"."""
    nombres = [d.proveedor_origen.nombre for d in entrada.detalles.all() if d.proveedor_origen_id]
    return ', '.join(dict.fromkeys(nombres))


def facturas_de(entrada: Entrada) -> str:
    """Facturas de las líneas de la entrada, sin repetir."""
    return ', '.join(dict.fromkeys(d.factura for d in entrada.detalles.all() if d.factura))


def referencia_entrada(entrada: Entrada) -> str:
    """Texto identificatorio de la entrada, para que la bitácora siga siendo
    legible cuando la entrada ya fue borrada y la FK quedó en NULL."""
    proveedores = proveedores_de(entrada) or 'Sin proveedor'
    referencia = f"#{entrada.id} · {entrada.fecha} · {proveedores} · {facturas_de(entrada) or 'sin factura'}"
    return referencia[:200]


class EdicionInvalida(Exception):
    """Error de negocio al aplicar una edición auditada."""


def entrada_tiene_salidas(entrada: Entrada) -> bool:
    """
    ¿Alguna línea de la entrada ya fue vendida o movida a otra cámara?

    Un movimiento entre cámaras también genera un SalidaDetalle, así que este
    mismo filtro cubre los dos casos.
    """
    return entrada.detalles.filter(salidas_detalle__isnull=False).exists()


def _normalizar(campo, valor):
    if valor is None:
        return ''
    texto = str(valor).strip()
    return texto.upper() if campo in CAMPOS_MAYUSCULAS else texto


def _como_texto(valor):
    return '' if valor in (None, '') else str(valor)


def _aplicar_a_objeto(obj, campos_validos, cambios, registros, entrada, detalle, motivo, usuario):
    for campo, valor_nuevo in cambios.items():
        if campo not in campos_validos:
            raise EdicionInvalida(
                f"El campo '{campo}' no se puede editar por esta vía: altera la contabilidad del inventario."
            )

        anterior = getattr(obj, campo)
        nuevo = _normalizar(campo, valor_nuevo)

        # fecha_caducidad y precio_venta_planeado admiten vaciarse (None).
        if campo in ('fecha_caducidad', 'precio_venta_planeado') and nuevo == '':
            nuevo = None

        if _como_texto(anterior) == _como_texto(nuevo):
            continue

        setattr(obj, campo, nuevo)
        registros.append(EdicionEntrada(
            entrada=entrada,
            entrada_detalle=detalle,
            entrada_referencia=referencia_entrada(entrada),
            linea_referencia=_descripcion_linea(detalle) if detalle else '',
            campo=campo,
            valor_anterior=_como_texto(anterior),
            valor_nuevo=_como_texto(nuevo),
            motivo=motivo,
            editado_por=usuario,
        ))


@transaction.atomic
def aplicar_edicion(entrada: Entrada, datos: dict, usuario) -> list:
    """
    Aplica una edición auditada y devuelve los registros de bitácora creados.

    `datos` tiene la forma:
        {
            "motivo": "Factura mal capturada",
            "cabecera": {"factura": "FAC-123"},
            "lineas": [{"id": 12, "fecha_caducidad": "2026-08-01"}]
        }
    """
    motivo = (datos.get('motivo') or '').strip()
    if not motivo:
        raise EdicionInvalida('El motivo de la edición es obligatorio.')

    registros = []

    cabecera = datos.get('cabecera') or {}
    if cabecera:
        _aplicar_a_objeto(
            entrada, CAMPOS_ENTRADA, cabecera, registros,
            entrada=entrada, detalle=None, motivo=motivo, usuario=usuario,
        )

    detalles_modificados = []
    for item in datos.get('lineas') or []:
        detalle_id = item.get('id')
        try:
            detalle = entrada.detalles.get(id=detalle_id)
        except EntradaDetalle.DoesNotExist:
            raise EdicionInvalida(f'La línea {detalle_id} no pertenece a esta entrada.')

        cambios = {k: v for k, v in item.items() if k != 'id'}
        antes = len(registros)
        _aplicar_a_objeto(
            detalle, CAMPOS_DETALLE, cambios, registros,
            entrada=entrada, detalle=detalle, motivo=motivo, usuario=usuario,
        )
        if len(registros) > antes:
            detalles_modificados.append(detalle)

    if not registros:
        raise EdicionInvalida('No hay cambios que guardar.')

    entrada.save()
    for detalle in detalles_modificados:
        detalle.save()
    EdicionEntrada.objects.bulk_create(registros)

    return registros


def _valor_bitacora(obj, campo):
    """Valor legible de un campo: las FK se guardan por su nombre, no por id."""
    valor = getattr(obj, campo, None)
    if valor is None:
        return ''
    if campo == 'es_internacional':
        return 'Internacional' if valor else 'Nacional'
    return str(valor)


def _descripcion_linea(detalle):
    return f"{detalle.producto} · lote {detalle.lote_proveedor} · {detalle.cajas} cajas"


def tomar_snapshot(entrada: Entrada) -> dict:
    """Foto de los campos auditables ANTES de aplicar una edición normal."""
    return {
        'cabecera': {c: _valor_bitacora(entrada, c) for c in CAMPOS_CABECERA_BITACORA},
        'lineas': {
            d.id: {
                **{c: _valor_bitacora(d, c) for c in CAMPOS_LINEA_BITACORA},
                '__descripcion': _descripcion_linea(d),
            }
            for d in entrada.detalles.select_related('producto', 'camara', 'proveedor_origen')
        },
    }


def registrar_cambios(entrada: Entrada, snapshot: dict, usuario, motivo: str = MOTIVO_INVENTARIO, correccion=None) -> list:
    """
    Compara el estado actual de la entrada contra `snapshot` y deja una fila de
    bitácora por cada campo cambiado, más una por línea agregada o eliminada.
    """
    entrada.refresh_from_db()
    registros = []
    referencia = referencia_entrada(entrada)

    for campo in CAMPOS_CABECERA_BITACORA:
        anterior = snapshot['cabecera'].get(campo, '')
        actual = _valor_bitacora(entrada, campo)
        if anterior != actual:
            registros.append(EdicionEntrada(
                entrada=entrada, entrada_detalle=None,
                entrada_referencia=referencia, linea_referencia='', campo=campo,
                valor_anterior=anterior, valor_nuevo=actual,
                motivo=motivo, editado_por=usuario, correccion=correccion,
            ))

    lineas_actuales = {d.id: d for d in entrada.detalles.select_related('producto', 'camara', 'proveedor_origen')}

    for detalle_id, valores in snapshot['lineas'].items():
        if detalle_id not in lineas_actuales:
            # La línea eliminada ya no existe, así que no se puede referenciar
            # con la FK: su descripción queda en linea_referencia.
            registros.append(EdicionEntrada(
                entrada=entrada, entrada_detalle=None,
                entrada_referencia=referencia, linea_referencia=valores['__descripcion'],
                campo='linea_eliminada',
                valor_anterior=valores['__descripcion'], valor_nuevo='',
                motivo=motivo, editado_por=usuario, correccion=correccion,
            ))

    for detalle_id, detalle in lineas_actuales.items():
        anteriores = snapshot['lineas'].get(detalle_id)
        if anteriores is None:
            registros.append(EdicionEntrada(
                entrada=entrada, entrada_detalle=detalle,
                entrada_referencia=referencia, linea_referencia=_descripcion_linea(detalle),
                campo='linea_agregada',
                valor_anterior='', valor_nuevo=_descripcion_linea(detalle),
                motivo=motivo, editado_por=usuario, correccion=correccion,
            ))
            continue

        for campo in CAMPOS_LINEA_BITACORA:
            anterior = anteriores.get(campo, '')
            actual = _valor_bitacora(detalle, campo)
            if anterior != actual:
                registros.append(EdicionEntrada(
                    entrada=entrada, entrada_detalle=detalle,
                    entrada_referencia=referencia, linea_referencia=_descripcion_linea(detalle),
                    campo=campo,
                    valor_anterior=anterior, valor_nuevo=actual,
                    motivo=motivo, editado_por=usuario, correccion=correccion,
                ))

    if registros:
        EdicionEntrada.objects.bulk_create(registros)
    return registros


def registrar_eliminacion(entrada: Entrada, usuario, motivo: str = MOTIVO_ELIMINACION) -> EdicionEntrada:
    """
    Deja constancia de la baja ANTES de borrar la entrada. Las FK quedan en NULL
    al borrarse (SET_NULL), pero `entrada_referencia` conserva de qué se trataba.
    """
    lineas = ' | '.join(_descripcion_linea(d) for d in entrada.detalles.select_related('producto'))
    return EdicionEntrada.objects.create(
        entrada=entrada,
        entrada_detalle=None,
        entrada_referencia=referencia_entrada(entrada),
        linea_referencia='',
        campo='entrada_eliminada',
        valor_anterior=lineas,
        valor_nuevo='',
        motivo=motivo,
        editado_por=usuario,
    )


def recibos_de(entrada: Entrada) -> str:
    """Recibos de ingreso (IMP) de las líneas de la entrada, sin repetir: "IMP-1, IMP-2"."""
    codigos = [d.lote_general.codigo for d in entrada.detalles.all() if d.lote_general_id]
    return ', '.join(sorted(set(codigos)))


@transaction.atomic
def editar_recibos(entrada: Entrada, recibos: dict, usuario) -> list:
    """
    Asigna el recibo de ingreso (IMP) de cada línea que va a cámara, aunque la
    entrada ya tenga salidas: el recibo es un dato del documento y no altera
    cajas, kilos ni costo. Los lotes trasladados lo heredan solos (se lee del
    lote raíz, ver EntradaDetalle.documento_origen).

    `recibos` es {detalle_id: codigo}; un código vacío deja la línea sin recibo.
    Las líneas que comparten un código comparten su LoteGeneral (también las de
    otras entradas), por lo que deben estar en la misma cámara. Deja una fila de
    bitácora por línea cambiada.
    """
    lineas = {d.id: d for d in entrada.detalles.select_related('producto', 'camara', 'lote_general')}
    nuevos = {}
    for detalle_id, codigo in recibos.items():
        linea = lineas.get(int(detalle_id))
        if linea is None:
            raise EdicionInvalida(f"La línea {detalle_id} no pertenece a esta entrada.")
        if not linea.camara_id:
            raise EdicionInvalida('Solo las líneas que van a cámara llevan recibo de ingreso.')
        nuevos[linea.id] = (codigo or '').strip().upper()

    camara_por_codigo = {}
    for detalle_id, codigo in nuevos.items():
        if not codigo:
            continue
        if len(codigo) > LoteGeneral._meta.get_field('codigo').max_length:
            raise EdicionInvalida(f"El recibo {codigo} es demasiado largo.")
        camara = lineas[detalle_id].camara_id
        if camara_por_codigo.setdefault(codigo, camara) != camara:
            raise EdicionInvalida(
                f"Las líneas con el recibo {codigo} deben estar en la misma cámara."
            )
    lotes = {lote.codigo: lote for lote in LoteGeneral.objects.select_related('camara').filter(codigo__in=camara_por_codigo)}
    for codigo, lote in lotes.items():
        # Un recibo ya registrado (de esta u otra entrada) conserva su cámara;
        # solo se le pueden sumar líneas de esa misma cámara.
        if lote.camara_id != camara_por_codigo[codigo]:
            raise EdicionInvalida(f"El recibo {codigo} ya existe en la cámara {lote.camara.nombre}.")

    referencia = referencia_entrada(entrada)
    registros = []
    anteriores = {l.lote_general_id for l in lineas.values() if l.lote_general_id}
    for detalle_id, codigo in nuevos.items():
        linea = lineas[detalle_id]
        anterior = linea.lote_general.codigo if linea.lote_general_id else ''
        if anterior == codigo:
            continue
        if codigo:
            lote = lotes.get(codigo)
            if lote is None:
                lote = lotes[codigo] = LoteGeneral.objects.create(
                    codigo=codigo, camara=linea.camara, fecha_recibo=entrada.fecha, creado_por=usuario,
                )
        else:
            lote = None
        EntradaDetalle.objects.filter(id=linea.id).update(lote_general=lote)
        registros.append(EdicionEntrada(
            entrada=entrada, entrada_detalle=linea,
            entrada_referencia=referencia, linea_referencia=_descripcion_linea(linea),
            campo='recibo_ingreso', valor_anterior=anterior, valor_nuevo=codigo,
            motivo=MOTIVO_RECIBO, editado_por=usuario,
        ))

    # Un recibo que ya no agrupa ninguna línea se borra para liberar su código.
    LoteGeneral.objects.filter(id__in=anteriores, entradas_detalle__isnull=True).delete()
    EdicionEntrada.objects.bulk_create(registros)
    return registros


def _llegadas_por_traslado(detalle_ids):
    """Líneas de llegada de los traslados de esos lotes, y de sus traslados, etc."""
    resultado, pendientes = [], list(detalle_ids)
    while pendientes:
        llegadas = list(
            EntradaDetalle.objects
            .filter(movimiento_camara_como_destino__entrada_detalle_origen_id__in=pendientes)
            .values_list('id', flat=True)
        )
        resultado += llegadas
        pendientes = llegadas
    return resultado


@transaction.atomic
def editar_datos_lote(entrada: Entrada, lineas: list, usuario) -> list:
    """
    Lote del proveedor y caducidad por línea, también en entradas con salidas:
    a veces no se tienen al capturar la compra. Son datos del producto físico,
    no tocan cajas, kilos ni costo. Los lotes trasladados a otra cámara los
    copian al moverse, así que el cambio se les pasa también.

    `lineas`: [{"id": 12, "lote_proveedor": "L-1", "fecha_caducidad": "2027-01-31"}].
    Deja bitácora en Auditoría de entradas.
    """
    campos = {'lote_proveedor', 'fecha_caducidad'}
    for item in lineas:
        sobrantes = set(item) - campos - {'id'}
        if sobrantes:
            raise EdicionInvalida(f"Por esta vía solo se corrigen lote y caducidad, no {', '.join(sorted(sobrantes))}.")
    registros = aplicar_edicion(entrada, {'motivo': MOTIVO_DATOS_LOTE, 'lineas': lineas}, usuario)

    for detalle in entrada.detalles.filter(id__in={r.entrada_detalle_id for r in registros}):
        llegadas = _llegadas_por_traslado([detalle.id])
        if llegadas:
            EntradaDetalle.objects.filter(id__in=llegadas).update(
                lote_proveedor=detalle.lote_proveedor, fecha_caducidad=detalle.fecha_caducidad,
            )
    return registros
