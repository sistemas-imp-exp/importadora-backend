
from decimal import Decimal

from django.db import transaction
from django.db.models import Exists, OuterRef, Prefetch, Q
from django.http import HttpResponse
from rest_framework import mixins, serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.response import Response

from security.permissions import AreaInventario

from .paginacion import PaginacionInventario
from .exportar_tablas import libro_entradas, libro_salidas

from .auditoria import (
    EdicionInvalida, editar_datos_lote, editar_recibos, entrada_tiene_salidas, facturas_de, proveedores_de, registrar_eliminacion,
)
from .models import (
    Camara,
    Cliente,
    EdicionEntrada,
    Empresa,
    Entrada,
    EntradaDetalle,
    LoteGeneral,
    MovimientoCamara,
    Producto,
    Proveedor,
    Salida,
    SalidaDetalle,
    kilos_salidos,
)
from .api_serializers import (
    CamaraSerializer,
    ClienteSerializer,
    EmpresaSerializer,
    EntradaDetalleSerializer,
    EntradaSerializer,
    LoteGeneralSerializer,
    MovimientoCamaraCrearSerializer,
    MovimientoCamaraSerializer,
    ProductoSerializer,
    ProveedorSerializer,
    SalidaDetalleSerializer,
    SalidaSerializer,
    folio_interno_traslado,
    folio_visible_traslado,
    validar_folio_traslado,
)


class EmpresaViewSet(viewsets.ModelViewSet):
    permission_classes = [AreaInventario]
    queryset = Empresa.objects.all()
    serializer_class = EmpresaSerializer

    def perform_create(self, serializer):
        serializer.save(creado_por=self.request.user)


class CamaraViewSet(viewsets.ModelViewSet):
    permission_classes = [AreaInventario]
    # creado_por se serializa anidado en todos los catalogos: sin el select_related
    # cada fila del listado dispara una consulta extra por su usuario.
    queryset = Camara.objects.select_related('creado_por', 'empresa')
    serializer_class = CamaraSerializer

    def perform_create(self, serializer):
        serializer.save(creado_por=self.request.user)


class ProveedorViewSet(viewsets.ModelViewSet):
    permission_classes = [AreaInventario]
    queryset = Proveedor.objects.select_related('creado_por')
    serializer_class = ProveedorSerializer

    def perform_create(self, serializer):
        serializer.save(creado_por=self.request.user)


class ClienteViewSet(viewsets.ModelViewSet):
    permission_classes = [AreaInventario]
    queryset = Cliente.objects.select_related('creado_por')
    serializer_class = ClienteSerializer

    def perform_create(self, serializer):
        serializer.save(creado_por=self.request.user)


class ProductoViewSet(viewsets.ModelViewSet):
    permission_classes = [AreaInventario]
    queryset = Producto.objects.select_related('creado_por')
    serializer_class = ProductoSerializer

    def perform_create(self, serializer):
        serializer.save(creado_por=self.request.user)


def _respuesta_excel(libro, nombre):
    respuesta = HttpResponse(content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    respuesta["Content-Disposition"] = f'attachment; filename="{nombre}"'
    libro.save(respuesta)
    return respuesta


class EntradaViewSet(viewsets.ModelViewSet):
    permission_classes = [AreaInventario]
    queryset = (
        Entrada.objects
        .select_related('creado_por', 'empresa')
        .prefetch_related(
            # Los detalles se traen con su consumo ya anotado y sus relaciones
            # resueltas (proveedor y recibo incluidos): es lo que evita las
            # miles de consultas por lote.
            Prefetch('detalles', queryset=EntradaDetalle.objects.con_consumo()),
        )
        .annotate(fue_editada=Exists(EdicionEntrada.objects.filter(entrada=OuterRef('pk'))))
    )
    serializer_class = EntradaSerializer
    pagination_class = PaginacionInventario

    def get_queryset(self):
        queryset = super().get_queryset()
        params = self.request.query_params

        busqueda = (params.get('busqueda') or '').strip()
        if busqueda:
            # Cubre lo que el usuario tiene a la mano del documento físico y lo
            # que ve en la tabla. Toca detalles, así que hace falta distinct().
            queryset = queryset.filter(
                Q(detalles__factura__icontains=busqueda)
                | Q(detalles__pedimento__icontains=busqueda)
                | Q(detalles__proveedor_origen__nombre__icontains=busqueda)
                | Q(detalles__lote_general__codigo__icontains=busqueda)
                | Q(detalles__lote_proveedor__icontains=busqueda)
                | Q(detalles__producto__talla__icontains=busqueda)
                | Q(detalles__producto__tipo__icontains=busqueda)
            ).distinct()

        desde = params.get('desde')
        if desde:
            queryset = queryset.filter(fecha__gte=desde)
        hasta = params.get('hasta')
        if hasta:
            queryset = queryset.filter(fecha__lte=hasta)
        empresa = params.get('empresa')
        if empresa:
            queryset = queryset.filter(empresa_id=empresa)

        return queryset

    @action(detail=True, methods=['patch'])
    def recibos(self, request, pk=None):
        """
        Recibo de ingreso (IMP) por línea, también en entradas con salidas: el
        folio suele llegar días después de capturar la entrada.
        Cuerpo: {"recibos": {"<detalle_id>": "IMP-123", ...}}.
        """
        entrada = self.get_object()
        recibos = request.data.get('recibos')
        if not isinstance(recibos, dict) or not recibos:
            return Response({'detail': 'Indica el recibo de al menos una línea.'}, status=status.HTTP_400_BAD_REQUEST)
        try:
            editar_recibos(entrada, recibos, request.user)
        except (EdicionInvalida, ValueError) as e:
            return Response({'detail': str(e)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(self.get_serializer(self.get_object()).data)

    @action(detail=True, methods=['patch'], url_path='datos-lote')
    def datos_lote(self, request, pk=None):
        """
        Lote del proveedor y caducidad por línea, también en entradas con
        salidas (no siempre se tienen al capturar la compra).
        Cuerpo: {"lineas": [{"id": 12, "lote_proveedor": "L-1", "fecha_caducidad": "2027-01-31"}]}.
        """
        entrada = self.get_object()
        lineas = request.data.get('lineas')
        if not isinstance(lineas, list) or not lineas:
            return Response({'detail': 'Indica al menos una línea.'}, status=status.HTTP_400_BAD_REQUEST)
        try:
            editar_datos_lote(entrada, lineas, request.user)
        except (EdicionInvalida, ValueError) as e:
            return Response({'detail': str(e)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(self.get_serializer(self.get_object()).data)

    @action(detail=True, methods=['get', 'post'])
    def correccion(self, request, pk=None):
        """
        Corrección completa de una entrada con salidas (ver inventario/correccion_entradas.py).
        GET: la entrada, las salidas/retiros/traslados de sus líneas y la `version`.
        POST: {version, motivo, fecha, empresa_id, es_internacional, detalles: [...],
               salidas: [{id, accion: "editar", lote: {linea: i} | {id: n}, cajas, total_kilos}
                         | {id, accion: "eliminar"}],
               confirmar: false → vista previa (no guarda) | true → guarda}.
        """
        from .correccion_entradas import ConflictoVersion, corregir, estado, puede_corregir, validar_datos_basicos

        entrada = self.get_object()
        try:
            if request.method == 'GET':
                datos = estado(entrada.id)
                datos['puede_corregir'] = puede_corregir(request.user)
                return Response(datos)
            if not puede_corregir(request.user):
                return Response(
                    {'detail': 'Solo un supervisor de Inventario puede corregir una entrada con salidas.'},
                    status=status.HTTP_403_FORBIDDEN,
                )
            validar_datos_basicos(request.data)
            resumen = corregir(
                entrada.id, request.data, request.user, confirmar=bool(request.data.get('confirmar')),
                contexto={'request': request},
            )
            return Response(resumen)
        except ConflictoVersion as e:
            return Response({'detail': str(e), 'code': 'version'}, status=status.HTTP_409_CONFLICT)
        except (EdicionInvalida, ValueError) as e:
            return Response({'detail': str(e)}, status=status.HTTP_400_BAD_REQUEST)

    @action(detail=False, methods=['get'])
    def excel(self, request):
        """La tabla de Entradas en Excel, con los mismos filtros y sin paginar."""
        entradas = self.filter_queryset(self.get_queryset()).filter(es_traslado=False)
        return _respuesta_excel(libro_entradas(entradas), "entradas.xlsx")

    @action(detail=False, methods=['get'])
    def resumen(self, request):
        """
        Lista ligera para selectores: id, fecha, proveedores y facturas (de sus
        líneas, sin repetir), sin lotes.

        La usa Auditoría de entradas, que necesita todas las entradas para su
        buscador pero ninguno de sus detalles hasta que se elige una.
        """
        entradas = (
            Entrada.objects
            .filter(es_traslado=False)
            .prefetch_related(Prefetch(
                'detalles', queryset=EntradaDetalle.objects.select_related('proveedor_origen').only(
                    'entrada_id', 'factura', 'proveedor_origen__nombre',
                ),
            ))
            .annotate(fue_editada=Exists(EdicionEntrada.objects.filter(entrada=OuterRef('pk'))))
            .order_by('-fecha')
        )
        return Response([
            {
                'id': e.id,
                'fecha': e.fecha.isoformat(),
                'proveedor': proveedores_de(e),
                'factura': facturas_de(e),
                'editado': e.fue_editada,
            }
            for e in entradas
        ])

    def perform_create(self, serializer):
        serializer.save(creado_por=self.request.user)

    def destroy(self, request, *args, **kwargs):
        entrada = self.get_object()

        if entrada_tiene_salidas(entrada):
            return Response(
                {'detail': (
                    'Esta entrada ya tiene salidas o movimientos entre cámaras registrados '
                    'y no puede eliminarse.'
                )},
                status=status.HTTP_400_BAD_REQUEST,
            )

        usuario = request.user if request.user.is_authenticated else None

        # El recibo puede ser compartido con otras entradas: solo se borra si
        # se queda sin líneas (libera su código).
        with transaction.atomic():
            registrar_eliminacion(entrada, usuario)
            recibos = set(entrada.detalles.exclude(lote_general=None).values_list('lote_general_id', flat=True))
            entrada.detalles.all().delete()
            LoteGeneral.objects.filter(id__in=recibos, entradas_detalle__isnull=True).delete()
            entrada.delete()

        return Response(status=status.HTTP_204_NO_CONTENT)


class LoteGeneralViewSet(viewsets.ModelViewSet):
    permission_classes = [AreaInventario]
    queryset = LoteGeneral.objects.select_related('creado_por', 'camara')
    serializer_class = LoteGeneralSerializer


class EntradaDetalleViewSet(viewsets.ModelViewSet):
    permission_classes = [AreaInventario]
    queryset = EntradaDetalle.objects.con_consumo()
    serializer_class = EntradaDetalleSerializer


class SalidaViewSet(viewsets.ModelViewSet):
    permission_classes = [AreaInventario]
    queryset = (
        Salida.objects
        .select_related('cliente', 'creado_por')
        .prefetch_related(
            # entrada_detalle entra aquí porque cada línea publica el lote y el
            # proveedor de origen: antes la tabla los buscaba en el navegador
            # descargando TODAS las entradas.
            'detalles__producto',
            'detalles__entrada_detalle__proveedor_origen',
            'detalles__entrada_detalle__lote_general',
            'detalles__entrada_detalle__entrada',
            'detalles__verificacion_cartera__usuario',
            'detalles__retiros',
            'detalles__retiro_de__salida',
        )
    )
    serializer_class = SalidaSerializer
    pagination_class = PaginacionInventario

    def destroy(self, request, *args, **kwargs):
        salida = self.get_object()
        if salida.folio_retiro:
            mensaje = 'Es un retiro de resguardo: se cancela desde Resguardos.'
        elif SalidaDetalle.objects.filter(retiro_de__salida=salida).exists():
            mensaje = 'Ya se entregó parte de su resguardo: cancela primero esos retiros en Resguardos.'
        else:
            return super().destroy(request, *args, **kwargs)
        return Response({'detail': mensaje}, status=status.HTTP_400_BAD_REQUEST)

    def perform_destroy(self, instance):
        from cartera.avisos import avisar_correccion, revisiones_de

        with transaction.atomic():
            revisiones = revisiones_de(instance)
            avisar_correccion(instance, revisiones, self.request.user, eliminada=True)
            instance.delete()

    def get_queryset(self):
        queryset = super().get_queryset()
        params = self.request.query_params

        busqueda = (params.get('busqueda') or '').strip()
        if busqueda:
            queryset = queryset.filter(
                Q(folio_de_salida__icontains=busqueda)
                | Q(cliente__nombre__icontains=busqueda)
                | Q(notas__icontains=busqueda)
                | Q(detalles__producto__talla__icontains=busqueda)
                | Q(detalles__producto__tipo__icontains=busqueda)
                # Recibo (lote) de la línea: el propio o, si llegó por traslado, el de origen.
                | Q(detalles__entrada_detalle__lote_general__codigo__icontains=busqueda)
                | Q(detalles__entrada_detalle__movimiento_camara_como_destino__entrada_detalle_origen__lote_general__codigo__icontains=busqueda)
            ).distinct()

        desde = params.get('desde')
        if desde:
            queryset = queryset.filter(fecha__gte=desde)
        hasta = params.get('hasta')
        if hasta:
            queryset = queryset.filter(fecha__lte=hasta)

        return queryset

    @action(detail=False, methods=['get'])
    def excel(self, request):
        """La tabla de Salidas en Excel, con los mismos filtros y sin paginar."""
        salidas = (
            self.filter_queryset(self.get_queryset())
            .filter(cliente__isnull=False)
            .prefetch_related(
                'detalles__camara', 'detalles__entrada_detalle__entrada', 'detalles__entrada_detalle__lote_general',
                'detalles__entrada_detalle__movimiento_camara_como_destino__entrada_detalle_origen__entrada',
                'detalles__entrada_detalle__movimiento_camara_como_destino__entrada_detalle_origen__lote_general',
            )
        )
        busqueda = (request.query_params.get('busqueda') or '').strip()
        return _respuesta_excel(libro_salidas(salidas, busqueda), "salidas.xlsx")

    @action(detail=False, methods=['get'], url_path='por-recibo')
    def por_recibo(self, request):
        """
        Salidas que ha tenido un recibo de ingreso (?recibo=IMP2083), una fila por
        línea: ventas, retiros de resguardo y traslados a otra cámara. El recibo de
        cada línea es el de documento_origen (el de destino si llegó por traslado),
        el mismo que muestran Existencias y Salidas.
        """
        recibo = (request.query_params.get('recibo') or '').strip()
        if not recibo:
            return Response({'detail': 'Indica el recibo.'}, status=400)
        origen = 'entrada_detalle__movimiento_camara_como_destino__entrada_detalle_origen'
        candidatas = (
            SalidaDetalle.objects
            .filter(
                Q(entrada_detalle__lote_general__codigo=recibo)
                | Q(entrada_detalle__lote_general__isnull=True, **{f'{origen}__lote_general__codigo': recibo})
            )
            .select_related(
                'salida__cliente', 'producto', 'camara', 'entrada_detalle__entrada',
                'entrada_detalle__lote_general', f'{origen}__entrada', f'{origen}__lote_general',
            )
            .order_by('-salida__fecha', '-salida_id', 'id')
        )
        lineas = [d for d in candidatas if d.entrada_detalle.documento_origen['recibo'] == recibo]
        return Response({
            'recibo': recibo,
            'total_kilos': str(sum((d.total_kilos - d.kilos_resguardo for d in lineas), Decimal('0'))),
            'lineas': [
                {
                    'id': d.id,
                    'salida_id': d.salida_id,
                    'fecha': d.salida.fecha,
                    'folio_de_salida': d.salida.folio_de_salida,
                    'folio_retiro': d.salida.folio_retiro,
                    'cliente': d.salida.cliente.nombre if d.salida.cliente_id else None,
                    'talla': d.producto.talla,
                    'tipo': d.producto.tipo,
                    'camara': d.camara.nombre if d.camara_id else '',
                    'cajas': d.cajas,
                    'total_kilos': str(d.total_kilos - d.kilos_resguardo),
                    'notas': ' · '.join(x for x in (d.salida.notas, d.notas) if x),
                }
                for d in lineas
            ],
        })

    def perform_create(self, serializer):
        serializer.save(creado_por=self.request.user)


class SalidaDetalleViewSet(viewsets.ModelViewSet):
    permission_classes = [AreaInventario]
    queryset = SalidaDetalle.objects.select_related('producto__creado_por', 'camara', 'salida')
    serializer_class = SalidaDetalleSerializer


class MovimientoCamaraViewSet(
    mixins.RetrieveModelMixin,
    mixins.ListModelMixin,
    viewsets.GenericViewSet,
):
    permission_classes = [AreaInventario]
    queryset = MovimientoCamara.objects.select_related(
        'entrada_detalle_origen__producto', 'entrada_detalle_destino',
        'camara_origen', 'camara_destino', 'salida_detalle', 'creado_por',
        # Lo que recorre documento_origen para los recibos de origen y destino
        # (un nivel de traslado previo): sin esto son varias consultas por fila.
        'entrada_detalle_origen__entrada', 'entrada_detalle_origen__lote_general',
        'entrada_detalle_origen__movimiento_camara_como_destino__entrada_detalle_origen__entrada',
        'entrada_detalle_origen__movimiento_camara_como_destino__entrada_detalle_origen__lote_general',
        'entrada_detalle_destino__entrada', 'entrada_detalle_destino__lote_general',
        'entrada_detalle_origen__proveedor_origen', 'entrada_detalle_destino__entrada__empresa',
    ).annotate(destino_kilos_vendidos=kilos_salidos('entrada_detalle_destino__salidas_detalle'))
    serializer_class = MovimientoCamaraSerializer

    @action(detail=True, methods=['patch'])
    def recibo(self, request, pk=None):
        """
        Recibo de ingreso de la mercancía en la cámara destino: {"recibo": "IMP-123"}.

        Se guarda en la línea de llegada del movimiento, nunca en la entrada
        original, y queda en la bitácora igual que "Editar recibo" de Entradas.
        Vacío lo quita y la línea vuelve a mostrar el recibo heredado del origen.
        """
        movimiento = self.get_object()
        if 'recibo' not in request.data:
            return Response({'recibo': 'Indica el recibo de ingreso.'}, status=status.HTTP_400_BAD_REQUEST)
        destino = movimiento.entrada_detalle_destino
        try:
            editar_recibos(destino.entrada, {destino.id: request.data.get('recibo') or ''}, request.user)
        except EdicionInvalida as e:
            return Response({'detail': str(e)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(self.get_serializer(self.get_object()).data)

    @action(detail=True, methods=['patch'])
    def folio(self, request, pk=None):
        """
        Número de salida del traslado: {"folio": "SI9750"}. Vacío lo quita
        (vuelve al folio interno). Único entre las salidas normales.
        """
        movimiento = self.get_object()
        if 'folio' not in request.data:
            return Response({'folio': 'Indica el folio de salida.'}, status=status.HTTP_400_BAD_REQUEST)
        salida = movimiento.salida_detalle.salida
        folio = (request.data.get('folio') or '').strip().upper()
        try:
            validar_folio_traslado(folio, excluir_salida_id=salida.id)
        except serializers.ValidationError as e:
            return Response({'folio': e.detail}, status=status.HTTP_400_BAD_REQUEST)
        if folio != folio_visible_traslado(salida.folio_de_salida):
            salida.folio_de_salida = folio or folio_interno_traslado()
            salida.save(update_fields=['folio_de_salida'])
        return Response(self.get_serializer(self.get_object()).data)

    def create(self, request, *args, **kwargs):
        entrada_serializer = MovimientoCamaraCrearSerializer(data=request.data)
        entrada_serializer.is_valid(raise_exception=True)
        movimiento = entrada_serializer.save(creado_por=request.user)
        salida_serializer = self.get_serializer(movimiento)
        return Response(salida_serializer.data, status=status.HTTP_201_CREATED)
