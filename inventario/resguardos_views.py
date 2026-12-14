"""
API de Resguardos (/api/resguardos/): la usan Inventario y Cartera por igual
(AreaInventarioOCartera), por eso vive fuera de /api/inventario/.
"""
from collections import defaultdict
from decimal import Decimal

from django.db import transaction
from django.db.models import F, Sum
from django.http import HttpResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import generics, serializers, status
from rest_framework.response import Response
from rest_framework.views import APIView

from security.permissions import AreaInventarioOCartera

from .existencias_views import _serializar as serializar_lote
from .models import Cliente, EntradaDetalle, Salida, SalidaDetalle
from .paginacion import PaginacionInventario
from .reportes import obtener_lotes_filtrados
from . import resguardos_reporte, resguardos_resumen
from .resguardos import (
    _kg, cancelar_retiro, editar_retiro, entregas_capturadas, quitar_lineas, venta_de, ligar_entregas, lineas_con_retirado, registrar_retiro, resguardos,
    retiros_de, serializar_resguardo, serializar_retiro,
)

VENTAS = Salida.objects.filter(cliente__isnull=False, folio_retiro__isnull=True).select_related('cliente')


def _pendientes(venta):
    return {l.id: l.kilos_resguardo - l.kilos_retirados for l in lineas_con_retirado().filter(salida=venta)}


class RetiroLineaSerializer(serializers.Serializer):
    retiro_de = serializers.PrimaryKeyRelatedField(queryset=SalidaDetalle.objects.filter(kilos_resguardo__gt=0))
    entrada_detalle = serializers.PrimaryKeyRelatedField(queryset=EntradaDetalle.objects.con_consumo())
    cajas = serializers.IntegerField(min_value=0)
    total_kilos = serializers.DecimalField(max_digits=15, decimal_places=3, min_value=Decimal('0.001'))


class RetiroResguardoSerializer(serializers.Serializer):
    venta = serializers.PrimaryKeyRelatedField(queryset=VENTAS)
    fecha = serializers.DateField()
    # Folio de la salida de cámara y nota del retiro (documentos en papel).
    folio_de_salida = serializers.CharField(max_length=30)
    notas = serializers.CharField(max_length=100)
    detalles = RetiroLineaSerializer(many=True)

    def validate_folio_de_salida(self, value):
        return value.strip().upper()

    def validate_notas(self, value):
        return value.strip().upper()

    def validate(self, data):
        venta, detalles = data['venta'], data['detalles']
        # El folio puede repetir el de otra salida del mismo cliente (venta y
        # entrega en el mismo papel), nunca el de otro cliente.
        if Salida.objects.filter(folio_de_salida=data['folio_de_salida']).exclude(cliente=venta.cliente).exists():
            raise serializers.ValidationError({'folio_de_salida': 'Ese folio ya es de una salida de otro cliente.'})
        # Si esa salida ya trae el producto sin precio, la entrega ya está
        # capturada: registrar otro retiro la descontaría dos veces.
        productos = {item['retiro_de'].producto_id for item in detalles}
        if entregas_capturadas(venta, data['folio_de_salida']).filter(producto_id__in=productos).exists():
            raise serializers.ValidationError({
                'folio_de_salida': (
                    f"La salida {data['folio_de_salida']} ya trae ese producto sin precio: "
                    'usa "Ligar entrega ya capturada" en vez de registrar otro retiro.'
                ),
            })
        if not detalles:
            raise serializers.ValidationError({'detalles': 'Agrega al menos un producto a entregar.'})
        if data['fecha'] < venta.fecha:
            raise serializers.ValidationError({'fecha': 'El retiro no puede ser anterior a la venta.'})

        pendientes = _pendientes(venta)
        por_linea, cajas_lote, kilos_lote, lotes = defaultdict(Decimal), defaultdict(int), defaultdict(Decimal), {}
        for item in detalles:
            linea, lote = item['retiro_de'], item['entrada_detalle']
            if linea.salida_id != venta.id:
                raise serializers.ValidationError({'detalles': 'Un retiro es de una sola venta: hay un producto de otra.'})
            # Puede salir de otro lote o proveedor, pero ha de ser el mismo producto.
            if lote.producto_id != linea.producto_id:
                raise serializers.ValidationError({
                    'detalles': f'El lote {lote.lote_proveedor} es de {lote.producto}, no de {linea.producto}.'
                })
            por_linea[linea.id] += item['total_kilos']
            lotes[lote.id] = lote
            cajas_lote[lote.id] += item['cajas']
            kilos_lote[lote.id] += item['total_kilos']

        for linea_id, kilos in por_linea.items():
            if kilos > pendientes.get(linea_id, Decimal('0')):
                linea = next(i['retiro_de'] for i in detalles if i['retiro_de'].id == linea_id)
                raise serializers.ValidationError({
                    'detalles': (
                        f'De {linea.producto} quedan {pendientes.get(linea_id, 0)} kg en resguardo; '
                        f'pediste {kilos} kg.'
                    )
                })
        for lote_id, lote in lotes.items():
            if cajas_lote[lote_id] > lote.cajas_disponibles or kilos_lote[lote_id] > lote.kilos_disponibles:
                raise serializers.ValidationError({
                    'detalles': (
                        f'No hay suficiente en el lote {lote.lote_proveedor} ({lote.producto}): '
                        f'disponibles {lote.cajas_disponibles} cajas · {lote.kilos_disponibles} kg.'
                    )
                })
        return data


class LigarLineaSerializer(serializers.Serializer):
    linea = serializers.PrimaryKeyRelatedField(queryset=SalidaDetalle.objects.select_related('salida', 'producto'))
    retiro_de = serializers.PrimaryKeyRelatedField(queryset=SalidaDetalle.objects.filter(kilos_resguardo__gt=0))


class LigarEntregaSerializer(serializers.Serializer):
    """Entrega ya capturada como salida normal que se liga como retiro de una venta en resguardo."""

    venta = serializers.PrimaryKeyRelatedField(queryset=VENTAS)
    folio_de_salida = serializers.CharField(max_length=30)
    lineas = LigarLineaSerializer(many=True)

    def validate_folio_de_salida(self, value):
        return value.strip().upper()

    def validate(self, data):
        venta, lineas = data['venta'], data['lineas']
        if not lineas:
            raise serializers.ValidationError({'lineas': 'Elige al menos una línea a ligar.'})
        validas = set(entregas_capturadas(venta, data['folio_de_salida']).values_list('id', flat=True))
        pendientes, por_linea, salidas = _pendientes(venta), defaultdict(Decimal), set()
        for item in lineas:
            linea, venta_linea = item['linea'], item['retiro_de']
            if linea.id not in validas:
                raise serializers.ValidationError({
                    'lineas': f'La línea de {linea.producto} no es una entrega sin precio de la salida {data["folio_de_salida"]}.'
                })
            if venta_linea.salida_id != venta.id or venta_linea.producto_id != linea.producto_id:
                raise serializers.ValidationError({'lineas': f'{linea.producto} no está en resguardo en esta venta.'})
            if linea.salida.fecha < venta.fecha:
                raise serializers.ValidationError({'lineas': 'La entrega no puede ser anterior a la venta.'})
            por_linea[venta_linea.id] += linea.total_kilos
            salidas.add(linea.salida)
        for linea_id, kilos in por_linea.items():
            pendiente = pendientes.get(linea_id, Decimal('0'))
            if kilos > pendiente:
                raise serializers.ValidationError({
                    'lineas': f'Se ligarían {_kg(kilos)} kg y en resguardo quedan {_kg(pendiente)} kg.'
                })
        data['salida'] = salidas.pop()
        return data


class EntregasCapturadasView(APIView):
    """Líneas de la salida ?folio= que se pueden ligar como retiro de la venta ?venta=."""

    permission_classes = [AreaInventarioOCartera]

    def get(self, request):
        venta = get_object_or_404(VENTAS, pk=request.query_params.get('venta') or 0)
        folio = (request.query_params.get('folio') or '').strip().upper()
        lineas = entregas_capturadas(venta, folio) if folio else []
        return Response([
            {
                'id': l.id,
                'producto_id': l.producto_id,
                'producto': f'{l.producto.talla} {l.producto.tipo}'.strip(),
                'fecha': l.salida.fecha.isoformat(),
                'notas': l.salida.notas,
                'lote_proveedor': l.entrada_detalle.lote_proveedor,
                'proveedor': l.entrada_detalle.proveedor_origen.nombre if l.entrada_detalle.proveedor_origen_id else '—',
                'camara': l.camara.nombre if l.camara_id else '—',
                'cajas': l.cajas,
                'kilos': _kg(l.total_kilos),
            }
            for l in lineas
        ])


class LigarEntregasView(APIView):
    permission_classes = [AreaInventarioOCartera]

    def post(self, request):
        serializer = LigarEntregaSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        retiro = ligar_entregas(serializer.validated_data, request.user)
        retiro = Salida.objects.prefetch_related(
            'detalles__producto', 'detalles__entrada_detalle__proveedor_origen', 'detalles__camara',
        ).select_related('creado_por').get(pk=retiro.pk)
        return Response(serializar_retiro(retiro), status=status.HTTP_201_CREATED)


class ResguardosView(generics.GenericAPIView):
    """Ventas con resguardo (?estado=pendiente|entregado|todos, ?cliente=, ?busqueda=), con sus retiros."""

    permission_classes = [AreaInventarioOCartera]
    pagination_class = PaginacionInventario

    def get(self, request):
        ventas, retiros = resguardos(request.query_params)
        pagina = self.paginate_queryset(ventas)
        por_venta = retiros_de(pagina, retiros)
        respuesta = self.get_paginated_response([serializar_resguardo(v, por_venta) for v in pagina])
        pendiente = ventas.aggregate(total=Sum(F('total_resguardo') - F('total_retirado')))['total']
        respuesta.data['kilos_pendientes'] = str((pendiente or Decimal('0')).quantize(Decimal('0.001')))
        return respuesta


class ResguardosArchivoView(APIView):
    """Control por nota en Excel o PDF, con los mismos filtros que la pantalla y sin paginar."""

    permission_classes = [AreaInventarioOCartera]

    def get(self, request, formato):
        params = request.query_params
        cliente = params.get('cliente')
        nombre_cliente = Cliente.objects.filter(pk=cliente).values_list('nombre', flat=True).first() if cliente and cliente.isdigit() else None
        filas = resguardos_reporte.filas_control(params)
        filtros = resguardos_reporte.descripcion_filtros(params, nombre_cliente)
        nombre = f'resguardos-{timezone.localdate():%Y-%m-%d}'
        if formato == 'pdf':
            respuesta = HttpResponse(resguardos_reporte.construir_pdf(filas, filtros).getvalue(), content_type='application/pdf')
            respuesta['Content-Disposition'] = f'attachment; filename="{nombre}.pdf"'
        else:
            respuesta = HttpResponse(
                resguardos_reporte.construir_excel(filas, filtros).getvalue(),
                content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
            )
            respuesta['Content-Disposition'] = f'attachment; filename="{nombre}.xlsx"'
        return respuesta


class RetirosView(APIView):
    permission_classes = [AreaInventarioOCartera]

    def post(self, request):
        serializer = RetiroResguardoSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        retiro = registrar_retiro(serializer.validated_data, request.user)
        retiro = Salida.objects.prefetch_related(
            'detalles__producto', 'detalles__entrada_detalle__proveedor_origen', 'detalles__camara',
        ).select_related('creado_por').get(pk=retiro.pk)
        return Response(serializar_retiro(retiro), status=status.HTTP_201_CREATED)


class RetiroDetalleView(APIView):
    permission_classes = [AreaInventarioOCartera]

    def put(self, request, pk):
        """
        Corrige un retiro (mismo cuerpo que al registrarlo) sin cancelarlo.
        Se valida como si el retiro no existiera: lo que tomaba vuelve al
        resguardo y a los lotes; si la corrección no es válida, nada cambia.
        """
        with transaction.atomic():
            retiro = get_object_or_404(Salida.objects.select_for_update(), pk=pk, folio_retiro__isnull=False)
            if retiro.entrega_ligada:
                return Response(
                    {'detail': 'Es una entrega ligada desde Salidas: corrígela allá o cancela el retiro.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            venta = venta_de(retiro)
            if str(request.data.get('venta')) != str(venta.id):
                transaction.set_rollback(True)
                return Response({'venta': 'Un retiro no se puede pasar a otra venta.'}, status=status.HTTP_400_BAD_REQUEST)
            quitar_lineas(retiro)
            serializer = RetiroResguardoSerializer(data=request.data)
            if not serializer.is_valid():
                transaction.set_rollback(True)
                return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
            editar_retiro(retiro, serializer.validated_data, request.user)
        retiro = Salida.objects.prefetch_related(
            'detalles__producto', 'detalles__entrada_detalle__proveedor_origen', 'detalles__camara',
        ).select_related('creado_por').get(pk=retiro.pk)
        return Response(serializar_retiro(retiro))

    def delete(self, request, pk):
        retiro = get_object_or_404(Salida, pk=pk, folio_retiro__isnull=False)
        cancelar_retiro(retiro, request.user)
        return Response(status=status.HTTP_204_NO_CONTENT)


class ClientesConResguardoView(APIView):
    """Clientes con al menos una venta en resguardo, para el filtro."""

    permission_classes = [AreaInventarioOCartera]

    def get(self, request):
        clientes = Cliente.objects.filter(
            salidas__folio_retiro__isnull=True, salidas__detalles__kilos_resguardo__gt=0,
        ).distinct().order_by('nombre')
        return Response([{'id': c.id, 'nombre': c.nombre} for c in clientes])


class LotesParaRetiroView(APIView):
    """Lotes con existencia de los productos indicados (?producto=1&producto=2): de dónde se entrega un retiro."""

    permission_classes = [AreaInventarioOCartera]

    def get(self, request):
        productos = [p for p in request.query_params.getlist('producto') if p.isdigit()]
        if not productos:
            return Response([])
        # ?retiro=<id>: al corregir un retiro también se ven los lotes que él
        # mismo dejó en cero (como ?salida= en Existencias).
        retiro = request.query_params.get('retiro')
        ids_extra = None
        if retiro and retiro.isdigit():
            ids_extra = list(SalidaDetalle.objects.filter(salida_id=retiro).values_list('entrada_detalle_id', flat=True))
        lotes = obtener_lotes_filtrados({}, ids_extra=ids_extra).filter(producto_id__in=productos)
        return Response([serializar_lote(lote) for lote in lotes])


class ResumenResguardosView(APIView):
    """Lo que cada cliente tiene por entregar, como la hoja RESUMEN RESG. (?cliente=)."""

    permission_classes = [AreaInventarioOCartera]

    def get(self, request, formato=None):
        resumen = resguardos_resumen.resumen_resguardos(request.query_params.get('cliente') or None)
        if formato is None:
            return Response(resguardos_resumen.serializar_resumen(resumen))
        nombre = f'resumen-resguardos-{timezone.localdate():%Y-%m-%d}'
        if formato == 'pdf':
            respuesta = HttpResponse(resguardos_resumen.construir_pdf(resumen).getvalue(), content_type='application/pdf')
            respuesta['Content-Disposition'] = f'attachment; filename="{nombre}.pdf"'
        else:
            respuesta = HttpResponse(
                resguardos_resumen.construir_excel(resumen).getvalue(),
                content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
            )
            respuesta['Content-Disposition'] = f'attachment; filename="{nombre}.xlsx"'
        return respuesta
