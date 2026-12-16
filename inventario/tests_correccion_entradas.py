"""Corrección completa de entradas con salidas (inventario/correccion_entradas.py)."""
from decimal import Decimal

from rest_framework.test import APITestCase

from notificaciones.models import CanalArea, Notificacion
from security.models import Area
from security.permissions import AREA_CARTERA, AREA_INVENTARIO, AREA_SUPERVISOR_INVENTARIO
from security.testing import crear_usuario_con_area

from .models import (
    Camara, Cliente, CorreccionEntrada, EdicionEntrada, Entrada, EntradaDetalle, MovimientoCamara, Producto,
    Proveedor, Salida, SalidaDetalle,
)
from .testing import empresa_importadora


def _linea_payload(d):
    """Una línea del GET de la entrada, en el formato de escritura."""
    return {
        "id": d["id"], "producto_id": d["producto"]["id"], "proveedor_id": d["proveedor_origen"]["id"],
        "factura": d["factura"], "pedimento": d["pedimento"], "lote_proveedor": d["lote_proveedor"],
        "camara": d["camara"], "cajas": d["cajas"], "peso_por_caja": d["peso_por_caja"],
        "total_kilos": d["total_kilos"], "costo_por_kilo": d["costo_por_kilo"],
        "precio_venta_planeado": d["precio_venta_planeado"], "fecha_caducidad": d["fecha_caducidad"],
        "observaciones": d["observaciones"],
    }


class CorreccionEntradaTests(APITestCase):
    def setUp(self):
        self.supervisor = crear_usuario_con_area("supervisor", AREA_INVENTARIO, AREA_SUPERVISOR_INVENTARIO)
        self.almacen = crear_usuario_con_area("almacen", AREA_INVENTARIO)
        Area.objects.get_or_create(codigo=AREA_CARTERA, defaults={"nombre": "Cartera"})
        CanalArea.objects.get_or_create(
            area_a=Area.objects.get(codigo=AREA_CARTERA), area_b=Area.objects.get(codigo=AREA_INVENTARIO),
        )
        self.client.force_authenticate(user=self.supervisor)
        self.camara = Camara.objects.create(nombre="REMAINS3", tipo=Camara.TIPO_PROPIA)
        self.otra = Camara.objects.create(nombre="REMAINS5", tipo=Camara.TIPO_PROPIA)
        self.producto = Producto.objects.create(talla="60-70", tipo="FREEZADO")
        self.correcto = Producto.objects.create(talla="70-80", tipo="FREEZADO")
        self.proveedor = Proveedor.objects.create(nombre="ACUAMAYA")
        self.cliente = Cliente.objects.create(nombre="CLIENTE")
        self.entrada = Entrada.objects.create(fecha="2026-10-01", empresa=empresa_importadora())
        self.lote = EntradaDetalle.objects.create(
            entrada=self.entrada, producto=self.producto, lote_proveedor="L1", camara=self.camara, cajas=100,
            peso_por_caja=Decimal("20"), total_kilos=Decimal("2000"), costo_por_kilo=Decimal("100"),
            proveedor_origen=self.proveedor, factura="F-1",
        )
        self.url = f"/api/inventario/entradas/{self.entrada.id}/correccion/"

    # -- ayudas -------------------------------------------------------------
    def _vender(self, folio="SI1", kilos="400", cajas=20, lote=None, precio="150"):
        lote = lote or self.lote
        r = self.client.post("/api/inventario/salidas/", {
            "folio_de_salida": folio, "cliente_id": self.cliente.id, "fecha": "2026-10-05", "notas": "N1",
            "detalles": [{"entrada_detalle": lote.id, "producto_id": lote.producto_id, "cajas": cajas,
                          "total_kilos": kilos, "precio_x_kilo": precio,
                          "total_venta": str(Decimal(kilos) * Decimal(precio))}],
        }, format="json")
        self.assertEqual(r.status_code, 201, r.data)
        return Salida.objects.get(pk=r.data["id"])

    def _mover(self, cajas=10, kilos="200"):
        r = self.client.post("/api/inventario/movimientos-camara/", {
            "entrada_detalle_origen": self.lote.id, "camara_destino": self.otra.id, "fecha": "2026-10-06",
            "cajas": cajas, "total_kilos": kilos,
        }, format="json")
        self.assertEqual(r.status_code, 201, r.data)
        return MovimientoCamara.objects.get(pk=r.data["id"])

    def _estado(self):
        r = self.client.get(self.url)
        self.assertEqual(r.status_code, 200, r.data)
        return r.data

    def _cuerpo(self, estado, confirmar=True, motivo="Datos del almacén corregidos", salidas=None, **cambios_linea):
        lineas = [_linea_payload(d) for d in estado["entrada"]["detalles"]]
        lineas[0].update(cambios_linea)
        return {
            "version": estado["version"], "motivo": motivo, "confirmar": confirmar,
            "fecha": estado["entrada"]["fecha"], "empresa_id": estado["entrada"]["empresa"]["id"],
            "es_internacional": estado["entrada"]["es_internacional"],
            "detalles": lineas, "salidas": salidas or [],
        }

    # -- pruebas ------------------------------------------------------------
    def test_solo_el_supervisor_corrige(self):
        self._vender()
        self.client.force_authenticate(user=self.almacen)
        estado = self._estado()
        self.assertFalse(estado["puede_corregir"])
        self.assertEqual(len(estado["dependientes"]), 1)
        r = self.client.post(self.url, self._cuerpo(estado, cajas=90), format="json")
        self.assertEqual(r.status_code, 403)
        # La edición normal sigue bloqueada con salidas.
        self.assertEqual(self.client.put(f"/api/inventario/entradas/{self.entrada.id}/", {}, format="json").status_code, 400)

    def test_cambiar_producto_la_vista_previa_no_guarda_y_la_venta_sigue_al_lote(self):
        venta = self._vender()
        estado = self._estado()
        r = self.client.post(self.url, self._cuerpo(estado, confirmar=False, producto_id=self.correcto.id), format="json")
        self.assertEqual(r.status_code, 200, r.data)
        self.assertTrue(any(c["campo"] == "producto" for c in r.data["entrada"]))
        self.assertEqual(r.data["salidas"][0]["accion"], "corregida")
        self.lote.refresh_from_db()
        self.assertEqual(self.lote.producto, self.producto)          # vista previa: nada cambió
        self.assertFalse(CorreccionEntrada.objects.exists())

        r = self.client.post(self.url, self._cuerpo(estado, producto_id=self.correcto.id), format="json")
        self.assertEqual(r.status_code, 200, r.data)
        self.lote.refresh_from_db()
        linea = venta.detalles.get()
        self.assertEqual((self.lote.producto, linea.producto), (self.correcto, self.correcto))
        correccion = CorreccionEntrada.objects.get()
        self.assertEqual(correccion.motivo, "Datos del almacén corregidos")
        self.assertEqual(correccion.usuario, self.supervisor)
        campos = set(EdicionEntrada.objects.filter(correccion=correccion).values_list("campo", flat=True))
        self.assertEqual(campos, {"producto", "salida_corregida"})

    def test_si_algo_cambio_mientras_se_corregia_se_rechaza(self):
        self._vender()
        estado = self._estado()
        self._vender(folio="SI2", kilos="100", cajas=5)
        r = self.client.post(self.url, self._cuerpo(estado, cajas=90), format="json")
        self.assertEqual((r.status_code, r.data["code"]), (409, "version"))

    def test_no_baja_de_lo_vendido_y_si_falla_no_cambia_nada(self):
        self._vender(kilos="400")
        estado = self._estado()
        r = self.client.post(self.url, self._cuerpo(estado, cajas=15, total_kilos="300"), format="json")
        self.assertEqual(r.status_code, 400)
        self.assertIn("de más", r.data["detail"])
        self.lote.refresh_from_db()
        self.assertEqual(self.lote.total_kilos, Decimal("2000"))
        self.assertFalse(CorreccionEntrada.objects.exists())

    def test_quitar_linea_exige_reasignar_sus_salidas_a_otro_lote(self):
        venta = self._vender()
        estado = self._estado()
        nueva = {**_linea_payload(estado["entrada"]["detalles"][0]), "producto_id": self.correcto.id}
        del nueva["id"]
        cuerpo = self._cuerpo(estado)
        cuerpo["detalles"] = [nueva]                                   # quita la línea original
        r = self.client.post(self.url, cuerpo, format="json")
        self.assertEqual(r.status_code, 400)
        self.assertIn("quitaste", r.data["detail"])

        cuerpo["salidas"] = [{"id": venta.detalles.get().id, "accion": "editar", "lote": {"linea": 0},
                              "cajas": 20, "total_kilos": "380"}]
        r = self.client.post(self.url, cuerpo, format="json")
        self.assertEqual(r.status_code, 200, r.data)
        self.assertFalse(EntradaDetalle.objects.filter(pk=self.lote.pk).exists())
        linea = venta.detalles.get()
        self.assertEqual(linea.entrada_detalle.entrada_id, self.entrada.id)
        self.assertEqual((linea.producto, linea.total_kilos, linea.total_venta), (self.correcto, Decimal("380"), Decimal("57000.00")))
        self.assertTrue(EdicionEntrada.objects.filter(campo="linea_eliminada").exists())

    def test_pasar_salida_a_lote_de_otra_entrada_y_eliminar_otra(self):
        otra_entrada = Entrada.objects.create(fecha="2026-09-01", empresa=empresa_importadora())
        externo = EntradaDetalle.objects.create(
            entrada=otra_entrada, producto=self.correcto, lote_proveedor="EXT", camara=self.camara, cajas=10,
            peso_por_caja=Decimal("20"), total_kilos=Decimal("200"), proveedor_origen=self.proveedor, factura="F-9",
        )
        uno = self._vender(folio="SI1", kilos="100", cajas=5)
        dos = self._vender(folio="SI2", kilos="100", cajas=5)
        estado = self._estado()
        salidas = [
            {"id": uno.detalles.get().id, "accion": "editar", "lote": {"id": externo.id}, "cajas": 5, "total_kilos": "100"},
            {"id": dos.detalles.get().id, "accion": "eliminar"},
        ]
        r = self.client.post(self.url, self._cuerpo(estado, salidas=salidas, observaciones="X"), format="json")
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(uno.detalles.get().entrada_detalle, externo)
        self.assertEqual(uno.detalles.get().factura_proveedor, "F-9")
        self.assertFalse(Salida.objects.filter(pk=dos.pk).exists())   # se quedó sin líneas

        # Un lote de otra entrada tampoco puede quedar con salidas de más.
        tres = self._vender(folio="SI3", kilos="100", cajas=5)
        estado = self._estado()
        salidas = [{"id": tres.detalles.get().id, "accion": "editar", "lote": {"id": externo.id}, "cajas": 10, "total_kilos": "150"}]
        r = self.client.post(self.url, self._cuerpo(estado, salidas=salidas, observaciones="Y"), format="json")
        self.assertEqual(r.status_code, 400)

    def test_traslado_propaga_producto_y_kilos_a_lo_que_llego(self):
        mov = self._mover(cajas=10, kilos="200")
        destino = mov.entrada_detalle_destino
        venta_destino = self._vender(folio="SI5", kilos="100", cajas=5, lote=destino)
        estado = self._estado()
        dep = estado["dependientes"][0]
        self.assertEqual((dep["tipo"], dep["traslado"]["destino_kilos_salidos"]), ("traslado", "100.000"))

        # El traslado no puede bajar de lo que ya salió de lo que llegó.
        salidas = [{"id": dep["id"], "accion": "editar", "lote": {"linea": 0}, "cajas": 4, "total_kilos": "80"}]
        r = self.client.post(self.url, self._cuerpo(estado, salidas=salidas), format="json")
        self.assertEqual(r.status_code, 400)
        # Tampoco se elimina si lo que llegó ya tiene salidas.
        salidas = [{"id": dep["id"], "accion": "eliminar"}]
        r = self.client.post(self.url, self._cuerpo(estado, salidas=salidas), format="json")
        self.assertEqual(r.status_code, 400)

        salidas = [{"id": dep["id"], "accion": "editar", "lote": {"linea": 0}, "cajas": 12, "total_kilos": "240"}]
        r = self.client.post(self.url, self._cuerpo(estado, salidas=salidas, producto_id=self.correcto.id, costo_por_kilo="110"), format="json")
        self.assertEqual(r.status_code, 200, r.data)
        destino.refresh_from_db()
        mov.refresh_from_db()
        self.assertEqual((destino.producto, destino.total_kilos, destino.cajas, destino.costo_por_kilo),
                         (self.correcto, Decimal("240"), 12, Decimal("110")))
        self.assertEqual(mov.cajas, 12)
        self.assertEqual(venta_destino.detalles.get().producto, self.correcto)
        self.assertEqual(len(r.data["cadena"]), 1)
        self.assertTrue(Notificacion.objects.filter(evento="entrada_corregida").exists())  # costo con ventas

    def test_retiro_de_resguardo_exige_lote_del_producto_de_su_venta(self):
        r = self.client.post("/api/inventario/salidas/", {
            "es_resguardo": True, "folio_de_salida": "", "cliente_id": self.cliente.id, "fecha": "2026-10-03",
            "notas": "R1", "detalles": [{"producto_id": self.producto.id, "cajas": 10, "total_kilos": "200"}],
        }, format="json")
        venta = Salida.objects.get(pk=r.data["id"])
        r = self.client.post("/api/resguardos/retiros/", {
            "venta": venta.id, "fecha": "2026-10-04", "folio_de_salida": "SI8", "notas": "R1",
            "detalles": [{"retiro_de": venta.detalles.get().id, "entrada_detalle": self.lote.id, "cajas": 5, "total_kilos": "100"}],
        }, format="json")
        self.assertEqual(r.status_code, 201, r.data)
        estado = self._estado()
        self.assertEqual(estado["dependientes"][0]["tipo"], "retiro")
        r = self.client.post(self.url, self._cuerpo(estado, producto_id=self.correcto.id), format="json")
        self.assertEqual(r.status_code, 400)
        self.assertIn("resguardo", r.data["detail"])

    def test_sin_cambios_no_guarda_y_motivo_obligatorio(self):
        self._vender()
        estado = self._estado()
        self.assertEqual(self.client.post(self.url, self._cuerpo(estado), format="json").status_code, 400)
        r = self.client.post(self.url, self._cuerpo(estado, motivo="", cajas=90, total_kilos="1800"), format="json")
        self.assertEqual(r.status_code, 400)
        self.assertIn("motivo", r.data["detail"])
        self.assertEqual(SalidaDetalle.objects.count(), 1)
