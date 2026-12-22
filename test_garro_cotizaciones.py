"""Tests de las cotizaciones (garro_cotizaciones.py, su rama del escritor y su comparador): sin base ni red. Datos inventados."""

import copy
import unittest
from datetime import date, datetime
from unittest import mock

import comparar_cotizaciones as cc
import garro_comandos as gcom
import garro_cotizaciones as gct
import garro_escritor as ge
from garro_cargas import NoCargable

AHORA = datetime(2026, 12, 22, 12, 0, 0, 5)
CFG = {"GARRO_BASE": "gestion"}


def propuesta(**cambios):
    p = {"clase": "cotizacion", "cliente_id": 5, "pedido": "PED-2026-0001", "fecha": "2026-12-28", "vigencia": "2027-01-28",
         "descuento_pct": 7, "requiere_revision": False, "total": 225.06,
         "renglones": [{"descripcion": "sillón uno  G1", "cantidad": 1, "precio_final": 121, "iva": 21},
                       {"descripcion": "SILLON UNO G1", "cantidad": 1, "precio_final": 121, "iva": 21}]}
    p.update(cambios)
    return p


def ref(**cambios):
    d = {"cliente": {"id": 5, "razon_social": "CLIENTE INVENTADO SA", "activo": True}, "operario_id": 9,
         "existentes": [], "largos": {"conceptos_presupuestos.des_concepto_presupuesto": 100}}
    d.update(cambios)
    return gct.Referencias(**d)


class Planificador(unittest.TestCase):
    def rechaza(self, codigo, p=None, **r):
        with self.assertRaises(NoCargable) as e:
            gct.planificar(p or propuesta(), ref(**r), AHORA)
        self.assertEqual(e.exception.codigo, codigo)

    def test_plan(self):
        plan = gct.planificar(propuesta(), ref(), AHORA)
        self.assertEqual(plan.total, 225.06)
        self.assertEqual([i["concepto"] for i in plan.items], ["SILLÓN UNO G1", "SILLON UNO G1"])  # los repetidos no se juntan
        self.assertAlmostEqual(plan.items[0]["fila"]["imp_neto_item_presupuesto"], 100)
        self.assertEqual((plan.cotizacion["porc_desc_presupuesto"], plan.cotizacion["obs_presupuesto"]), (-7, "PEDIDO PED-2026-0001"))

    def test_las_columnas_del_plan_son_las_de_la_receta(self):
        plan = gct.planificar(propuesta(), ref(), AHORA)
        self.assertEqual(set(plan.cotizacion), set(gct.COLUMNAS["presupuestos"][1:]))
        self.assertEqual({t: set(c) for t, c in gct.COLUMNAS.items()}, {t: set(c) for t, c in gct.TIPOS.items()})

    def test_dias_entrega_sale_de_las_existentes(self):
        plan = gct.planificar(propuesta(), ref(dias_entrega=15), AHORA)
        self.assertEqual(plan.cotizacion["dias_entrega"], 15)
        self.assertIn("15", plan.avisos[0])

    def test_rechazos(self):
        r = propuesta()["renglones"][0]
        for codigo, cambio in [("total", {"total": 225.2}), ("total", {"total": None}), ("precio", {"renglones": [{**r, "precio_final": None}]}),
                               ("precio", {"renglones": [{**r, "precio_final": 0}]}), ("cantidad", {"renglones": [{**r, "cantidad": 1.5}]}),
                               ("iva", {"renglones": [{**r, "iva": 10.5}]}), ("descripcion", {"renglones": [{**r, "descripcion": "x" * 101}]}),
                               ("descripcion", {"renglones": [{**r, "descripcion": "x" * 300}]}), ("renglones", {"renglones": []}),
                               ("descuento", {"descuento_pct": -7}), ("descuento", {"descuento_pct": None}), ("pedido", {"pedido": "4300"}),
                               ("fecha", {"vigencia": "2026-12-01"}), ("fecha", {"fecha": "28/12/2026"}), ("requiere_revision", {"requiere_revision": None}),
                               ("cliente", {"cliente_id": 6}), ("parecidas_aceptadas", {"parecidas_aceptadas": ["x"]})]:
            with self.subTest(codigo=codigo, cambio=cambio):
                self.rechaza(codigo, propuesta(**cambio))
        self.rechaza("cliente", cliente={"id": 5, "razon_social": "X", "activo": False})
        self.rechaza("sin_operario", operario_id=None)

    def test_duplicados(self):
        otra = {"id": 77, "obs": "", "fecha": date(2026, 12, 28), "estado": "PENDIENTE", "del_cliente": True}
        self.rechaza("posible_duplicado", existentes=[otra])
        gct.planificar(propuesta(parecidas_aceptadas=[77]), ref(existentes=[otra]), AHORA)
        mismo = {**otra, "obs": "PEDIDO PED-2026-0001"}
        self.rechaza("ya_cargado", propuesta(parecidas_aceptadas=[77]), existentes=[mismo])
        gct.planificar(propuesta(), ref(existentes=[{**mismo, "obs": "PEDIDO PED-2026-00012", "fecha": None}]), AHORA)


class SoloCopia(unittest.TestCase):
    def test_nunca_escribe_en_la_base_real(self):
        for base in (None, "gestion", "GESTION"):
            with self.subTest(base=base), mock.patch.object(ge, "conectar_garro") as con:
                r = ge.cargar_una(CFG, {"id": 1, "modo": "real", "payload": {"propuesta": propuesta()}}, False, AHORA, base)
                self.assertEqual((r["estado"], r["codigo"]), ("rechazada", "solo_copia"))
                con.assert_not_called()

    def test_no_es_una_clase_de_la_cola(self):
        self.assertNotIn(gct.CLASE, ge.CLASES_DE_LA_COLA)
        r = ge.cargar_una(CFG, {"id": 1, "clase": "compra", "payload": {"propuesta": propuesta()}}, True, AHORA)
        self.assertEqual(r["codigo"], "clase")

    def test_el_comando_remoto_exige_una_copia(self):
        with self.assertRaises(gcom.ErrorComando):
            gcom.validar("escritor_archivo", {"payload": {}, "escribir": True}, CFG)
        a = gcom.validar("comparar", {"base": "gestion_prueba", "humano": 1, "bot": 2, "clase": "cotizacion"}, CFG)
        self.assertIn("comparar_cotizaciones.py", gcom.armar("comparar", a, python="p", aqui="/x", config="c")[0][1])


class Comparador(unittest.TestCase):
    def cotizacion(self, **cab):
        plan = gct.planificar(propuesta(), ref(), AHORA)
        return {"presupuestos": [{"id_presupuesto": 1, **plan.cotizacion, **cab}],
                "presupuestos_x_clientes": [{"id_presupuesto_x_cliente": 1, "fk_id_cliente": 5, "fk_id_presupuesto": 1}],
                "items_presupuesto": [{"id_item_presupuesto": n, "fk_id_presupuesto": 1, **i["fila"]} for n, i in enumerate(plan.items)],
                "conceptos_presupuestos": [{"id_concepto_presupuesto": n, "des_concepto_presupuesto": i["concepto"]} for n, i in enumerate(plan.items)],
                "conceptos_x_items_presupuesto": [{"id_concepto_x_item_presupuesto": n, "fk_id_concepto_presupuesto": n, "fk_id_item_presupuesto": n}
                                                  for n in range(2)]}

    def test_iguales_y_distintas(self):
        self.assertEqual(cc.comparar(self.cotizacion(), self.cotizacion())["inesperadas"], 0)
        r = cc.comparar(self.cotizacion(des_recordatorio_presupuesto=None), self.cotizacion())
        self.assertEqual([x[1] for x in r["lineas"] if x[4] == "DISTINTA"], ["des_recordatorio_presupuesto"])
        sin = copy.deepcopy(self.cotizacion()); sin["conceptos_x_items_presupuesto"] = []
        self.assertTrue(cc.comparar(sin, self.cotizacion())["problemas"])


if __name__ == "__main__":
    unittest.main()
