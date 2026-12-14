"""Correcciones pedidas por el área (dic-2026): lote y caducidad después, folio en traslados, orden de existencias."""
from decimal import Decimal

from rest_framework.test import APITestCase

from security.permissions import AREA_INVENTARIO
from security.testing import crear_usuario_con_area

from .models import Camara, Cliente, EdicionEntrada, Entrada, EntradaDetalle, Producto, Proveedor, Salida
from .reporte_camaras import construir_reporte
from .testing import empresa_importadora


class CorreccionesInventarioTests(APITestCase):
    def setUp(self):
        self.usuario = crear_usuario_con_area("almacen", AREA_INVENTARIO)
        self.client.force_authenticate(user=self.usuario)
        self.camara = Camara.objects.create(nombre="REMAINS3", tipo=Camara.TIPO_PROPIA)
        self.otra = Camara.objects.create(nombre="REMAINS5", tipo=Camara.TIPO_PROPIA)
        self.producto = Producto.objects.create(talla="60-70", tipo="FREEZADO")
        self.entrada = Entrada.objects.create(fecha="2026-10-01", empresa=empresa_importadora())
        self.lote = EntradaDetalle.objects.create(
            entrada=self.entrada, producto=self.producto, lote_proveedor="", camara=self.camara, cajas=100,
            peso_por_caja=Decimal("20"), total_kilos=Decimal("2000"),
            proveedor_origen=Proveedor.objects.create(nombre="ACUAMAYA"), factura="F-1",
        )
        self.cliente = Cliente.objects.create(nombre="CLIENTE")

    def _vender(self, folio="SI1"):
        r = self.client.post("/api/inventario/salidas/", {
            "folio_de_salida": folio, "cliente_id": self.cliente.id, "fecha": "2026-10-05", "notas": "N1",
            "detalles": [{"entrada_detalle": self.lote.id, "producto_id": self.producto.id,
                          "cajas": 5, "total_kilos": "100"}],
        }, format="json")
        self.assertEqual(r.status_code, 201, r.data)

    def _mover(self, **extra):
        return self.client.post("/api/inventario/movimientos-camara/", {
            "entrada_detalle_origen": self.lote.id, "camara_destino": self.otra.id, "fecha": "2026-10-06",
            "cajas": 10, "total_kilos": "200", **extra,
        }, format="json")

    def test_lote_y_caducidad_despues_aunque_tenga_salidas_y_pasan_al_traslado(self):
        self._vender()
        destino = self._mover().data["entrada_detalle_destino"]
        r = self.client.patch(f"/api/inventario/entradas/{self.entrada.id}/datos-lote/", {
            "lineas": [{"id": self.lote.id, "lote_proveedor": "l-99", "fecha_caducidad": "2027-03-31"}],
        }, format="json")
        self.assertEqual(r.status_code, 200, r.data)
        self.lote.refresh_from_db()
        self.assertEqual((self.lote.lote_proveedor, str(self.lote.fecha_caducidad)), ("L-99", "2027-03-31"))
        llegada = EntradaDetalle.objects.get(pk=destino)
        self.assertEqual((llegada.lote_proveedor, str(llegada.fecha_caducidad)), ("L-99", "2027-03-31"))
        self.assertEqual(EdicionEntrada.objects.filter(campo__in=["lote_proveedor", "fecha_caducidad"]).count(), 2)

    def test_datos_lote_no_permite_otros_campos(self):
        r = self.client.patch(f"/api/inventario/entradas/{self.entrada.id}/datos-lote/", {
            "lineas": [{"id": self.lote.id, "cajas": 1}],
        }, format="json")
        self.assertEqual(r.status_code, 400)

    def test_traslado_con_folio_de_salida_editable_y_unico(self):
        self._vender(folio="SI9000")
        self.assertEqual(self._mover(folio_salida="si9000").status_code, 400)
        movimiento = self._mover(folio_salida="si9001").data
        self.assertEqual(movimiento["folio_salida"], "SI9001")
        sin_folio = self._mover().data
        self.assertEqual(sin_folio["folio_salida"], "")
        r = self.client.patch(f"/api/inventario/movimientos-camara/{sin_folio['id']}/folio/", {"folio": "SI9002"}, format="json")
        self.assertEqual((r.status_code, r.data["folio_salida"]), (200, "SI9002"))
        r = self.client.patch(f"/api/inventario/movimientos-camara/{sin_folio['id']}/folio/", {"folio": "SI9001"}, format="json")
        self.assertEqual(r.status_code, 400)
        r = self.client.patch(f"/api/inventario/movimientos-camara/{sin_folio['id']}/folio/", {"folio": ""}, format="json")
        self.assertEqual(r.data["folio_salida"], "")
        self.assertTrue(Salida.objects.get(detalles__movimiento_camara__id=sin_folio["id"]).folio_de_salida.startswith("MOV-"))

    def test_existencias_lo_mas_reciente_arriba(self):
        nueva = Entrada.objects.create(fecha="2026-01-01", empresa=empresa_importadora())
        EntradaDetalle.objects.create(
            entrada=nueva, producto=self.producto, lote_proveedor="NUEVO", camara=self.camara, cajas=1,
            peso_por_caja=Decimal("20"), total_kilos=Decimal("20"),
        )
        datos = self.client.get("/api/inventario/existencias/").data
        self.assertEqual(datos[0]["lote_proveedor"], "NUEVO")

    def test_resumenes_remains_y_general(self):
        Camara.objects.create(nombre="FRIGARSA", tipo=Camara.TIPO_PROPIA)
        mexico = Camara.objects.get(nombre="FRIGARSA")
        EntradaDetalle.objects.create(
            entrada=self.entrada, producto=self.producto, lote_proveedor="MX", camara=mexico, cajas=1,
            peso_por_caja=Decimal("20"), total_kilos=Decimal("20"),
        )
        self._mover()
        from datetime import date
        remains = construir_reporte(date(2026, 12, 31), "remains")
        self.assertEqual([(c["camara"]["nombre"], c["total"]) for c in remains],
                         [("CÁMARAS REMAINS (3, 5 Y 8)", Decimal("2000"))])
        general = construir_reporte(date(2026, 12, 31), "general")
        self.assertEqual([(c["camara"]["nombre"], c["total"]) for c in general],
                         [("TODAS LAS CÁMARAS", Decimal("2020"))])
