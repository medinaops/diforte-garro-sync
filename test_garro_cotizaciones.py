"""Tests de las cotizaciones (garro_cotizaciones.py, su rama del escritor y su comparador): sin base ni red. Datos inventados."""

import copy
import json
import os
import tempfile
import unittest
from datetime import date, datetime
from unittest import mock

import comparar_cotizaciones as cc
import garro_comandos as gcom
import garro_cotizaciones as gct
import garro_escritor as ge
from garro_cargas import NoCargable

AHORA = datetime(2026, 12, 22, 12, 0, 0, 5)
CFG = {"GARRO_BASE": "gestion", "CARGAS": "1", "CARGAS_REAL": "1"}


def propuesta(**cambios):
    p = {"clase": "cotizacion", "cliente_id": 5, "pedido": "PED-2026-0001", "fecha": "2026-12-28", "vigencia": "2027-01-28",
         "descuento_pct": 7, "requiere_revision": False, "total": 225.06,
         "renglones": [{"descripcion": "sillón uno  G1", "cantidad": 1, "precio_final": 121, "iva": 21},
                       {"descripcion": "SILLON UNO G1", "cantidad": 1, "precio_final": 121, "iva": 21}]}
    p.update(cambios)
    return p


REAL = propuesta(origen="produccion")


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
        self.assertEqual([i["concepto"] for i in plan.items], ["SILLÓN UNO G1", "SILLON UNO G1"])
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

    def test_tope_de_renglones_y_repetidos(self):
        def con(n):
            return propuesta(descuento_pct=0, total=121 * n, renglones=[{"descripcion": f"SILLON {i}", "cantidad": 1, "precio_final": 121, "iva": 21} for i in range(n)])
        self.assertEqual(len(gct.planificar(con(25), ref(), AHORA).items), 25)
        self.rechaza("renglones", con(26))
        dos = con(2)
        dos["renglones"][1]["descripcion"] = "  sillon   0 "
        self.rechaza("renglon_repetido", dos)

    def test_prueba_lo_dice_en_la_observacion(self):
        plan = gct.planificar(propuesta(prueba=True), ref(), AHORA)
        self.assertEqual(plan.cotizacion["obs_presupuesto"], "PRUEBA NO FACTURAR - PEDIDO PED-2026-0001")
        self.assertEqual(gct.planificar(propuesta(prueba=False), ref(), AHORA).cotizacion["obs_presupuesto"], "PEDIDO PED-2026-0001")
        self.rechaza("prueba", propuesta(prueba="si"))
        # Mientras esté la de prueba, el pedido figura como cargado.
        self.rechaza("ya_cargado", existentes=[{"id": 77, "obs": plan.cotizacion["obs_presupuesto"], "fecha": None, "estado": "PENDIENTE", "del_cliente": True}])

    def test_duplicados(self):
        otra = {"id": 77, "obs": "", "fecha": date(2026, 12, 28), "estado": "PENDIENTE", "del_cliente": True}
        self.rechaza("posible_duplicado", existentes=[otra])
        gct.planificar(propuesta(parecidas_aceptadas=[77]), ref(existentes=[otra]), AHORA)
        mismo = {**otra, "obs": "PEDIDO PED-2026-0001"}
        self.rechaza("ya_cargado", propuesta(parecidas_aceptadas=[77]), existentes=[mismo])
        gct.planificar(propuesta(), ref(existentes=[{**mismo, "obs": "PEDIDO PED-2026-00012", "fecha": None}]), AHORA)

    def test_una_aceptada_a_la_que_le_cambiaron_el_total_ya_no_cuenta(self):
        otra = {"id": 77, "obs": "PEDIDO PED-2026-0009", "fecha": date(2026, 12, 28), "estado": "PENDIENTE", "del_cliente": True, "total": 1000.0}
        prod = {"origen": "produccion", "parecidas_aceptadas": [77]}
        gct.planificar(propuesta(**prod, parecidas_totales={"77": 1000.4}), ref(existentes=[otra]), AHORA)
        for totales in ({"77": 900}, {}, None, {"77": None}, {"78": 1000}):
            with self.subTest(totales=totales):
                self.rechaza("posible_duplicado", propuesta(**prod, parecidas_totales=totales), existentes=[otra])
        self.rechaza("posible_duplicado", propuesta(**prod, parecidas_totales={"77": 1000}), existentes=[{**otra, "total": None}])
        self.rechaza("parecidas_aceptadas", propuesta(**prod, parecidas_totales=[1000]), existentes=[otra])

    def test_si_hay_varias_del_pedido_vale_la_del_cliente_que_no_es_de_prueba(self):
        de_prueba = {"id": 70, "obs": "PRUEBA NO FACTURAR - PEDIDO PED-2026-0001", "fecha": None, "estado": "PENDIENTE", "del_cliente": True}
        ajena = {**de_prueba, "id": 71, "obs": "PEDIDO PED-2026-0001", "del_cliente": False}
        buena = {**ajena, "id": 72, "del_cliente": True}
        for existentes, esperado in (([de_prueba, ajena, buena], (72, True, False)), ([de_prueba], (70, True, True)), ([ajena], (71, False, False))):
            with self.subTest(esperado=esperado), self.assertRaises(gct.YaCargada) as c:
                gct.planificar(propuesta(), ref(existentes=existentes), AHORA)
            self.assertEqual((c.exception.cotizacion_id, c.exception.del_cliente, c.exception.prueba), esperado)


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


class PedidaPorProduccion(unittest.TestCase):
    """A la base real solo llega lo que pide producción por --archivo; todo lo demás sigue rechazado."""

    def cargar(self, p, base=None, carga_id="real-1", cfg=CFG, **carga):
        with mock.patch.object(ge, "conectar_garro", side_effect=ge.gc.NoCargable("llego", "")) as con:
            return ge.cargar_una(cfg, {"id": carga_id, "payload": {"propuesta": p}, **carga}, False, AHORA, base), con

    def test_llega_a_la_base_real(self):
        r, con = self.cargar(REAL)
        self.assertEqual(r["codigo"], "llego")
        con.assert_called_once_with(CFG, solo_lectura=False, base=None)
        gcom.validar("escritor_archivo", {"payload": {"propuesta": REAL}, "escribir": True}, CFG)

    def test_sin_ese_origen_o_de_prueba_no(self):
        for p in (None, [], "x", {}, propuesta(), propuesta(origen="otro"), propuesta(origen=True), {**REAL, "prueba": True}, {**REAL, "prueba": "no"},
                  {**REAL, "prueba": None}, {**REAL, "clase": "compra"}):
            with self.subTest(p=p):
                self.assertFalse(gct.habilitada_en_real(p))
                with self.assertRaises(gcom.ErrorComando):
                    gcom.validar("escritor_archivo", {"payload": {"propuesta": p}, "escribir": True}, CFG)
        for p in (propuesta(), {**REAL, "prueba": True}):
            r, con = self.cargar(p)
            self.assertEqual(r["codigo"], "solo_copia")
            con.assert_not_called()

    def test_ni_por_la_cola_ni_nombrando_la_base(self):
        for args in ({"carga_id": 7}, {"carga_id": "copia-1"}, {"carga_id": "real-x"}, {"base": "gestion"}):
            with self.subTest(args=args):
                r, con = self.cargar(REAL, **args)
                self.assertEqual(r["codigo"], "solo_copia")
                con.assert_not_called()
        r, con = self.cargar(REAL, clase="compra")
        self.assertEqual(r["codigo"], "clase")
        con.assert_not_called()

    def test_si_ya_estaba_devuelve_su_numero_y_su_total_y_no_escribe(self):
        con = mock.MagicMock()
        ya = ref(existentes=[{"id": 77, "obs": "PEDIDO PED-2026-0001", "fecha": None, "estado": "PENDIENTE", "del_cliente": True, "total": 1234.5}])
        with mock.patch.object(ge, "conectar_garro", return_value=con), mock.patch.object(ge, "verificar_estructura"), \
                mock.patch.object(ge, "leer_referencias_cotizacion", return_value=ya), mock.patch.object(ge, "diario_escribir") as diario, \
                mock.patch.object(ge, "escribir_cotizacion") as escribir:
            r = ge.cargar_una(CFG, {"id": "real-1", "payload": {"propuesta": REAL}}, False, AHORA)
        self.assertEqual((r["estado"], r["codigo"], r["cotizacion_id"]), ("rechazada", "ya_cargado", 77))
        self.assertEqual((r["cotizacion_total"], r["del_cliente"], r["prueba"]), (1234.5, True, False))
        escribir.assert_not_called()
        diario.assert_not_called()
        con.commit.assert_not_called()

    def test_con_la_escritura_real_apagada_no_escribe(self):
        for apagada in ({"CARGAS": "0"}, {"CARGAS_REAL": "0"}, {"CARGAS_REAL": ""}):
            with self.subTest(apagada=apagada):
                r, con = self.cargar(REAL, cfg={**CFG, **apagada})
                self.assertEqual(r["codigo"], "apagada")
                con.assert_not_called()
        r, _ = self.cargar(REAL, cfg={"GARRO_BASE": "gestion"})
        self.assertEqual(r["codigo"], "apagada")

    def test_lo_escrito_en_real_se_encuentra_para_deshacerlo(self):
        """Escribe y busca con el diario de verdad (un archivo): el nombre de la base tiene que ser el mismo."""
        escrito = {k: v for k, v in DeshacerEnReal.ESCRITO.items() if k != "huella"}
        with tempfile.TemporaryDirectory() as d, mock.patch.object(ge, "DIARIO", os.path.join(d, "diario.jsonl")), \
                mock.patch.object(ge, "conectar_garro"), mock.patch.object(ge, "verificar_estructura", return_value={}), \
                mock.patch.object(ge, "leer_referencias_cotizacion", return_value=ref()), mock.patch.object(ge, "huella", return_value="h"), \
                mock.patch.object(ge, "escribir_cotizacion", return_value=dict(escrito)), mock.patch.object(ge, "verificar_cotizacion"):
            for carga_id, base in (("real-1", None), ("copia-1", "gestion_prueba")):
                r = ge.cargar_una(CFG, {"id": carga_id, "payload": {"propuesta": REAL}}, False, AHORA, base)
                self.assertEqual(r["estado"], "cargada")
                self.assertEqual(ge._escrito_de_la_carga(CFG, carga_id, base), {**escrito, "huella": "h"})
            with self.assertRaises(ge.ErrorDeshacer):
                ge._escrito_de_la_carga(CFG, "real-1", "gestion_prueba")

    def test_linea_de_comandos(self):
        def correr(p, *extra):
            with tempfile.TemporaryDirectory() as d, mock.patch.object(ge.g, "leer_archivo", return_value=CFG), \
                    mock.patch("builtins.print"), \
                    mock.patch.object(ge, "cargar_una", return_value={"estado": "cargada"}) as carga:
                ruta = os.path.join(d, "c.json")
                with open(ruta, "w", encoding="utf-8") as f:
                    json.dump({"payload": {"propuesta": p}}, f)
                return ge.main(["--archivo", ruta, *extra]), carga
        codigo, carga = correr(REAL, "--escribir")
        self.assertEqual(codigo, 0)
        self.assertRegex(carga.call_args.args[1]["id"], r"^real-[0-9]+$")
        self.assertFalse(carga.call_args.kwargs["en_seco"])
        for p, extra in ((propuesta(), ["--escribir"]), ({**REAL, "prueba": True}, ["--escribir"]), (REAL, ["--escribir", "--base", "gestion"]),
                         ({"clase": "compra"}, ["--escribir"])):
            codigo, carga = correr(p, *extra)
            self.assertEqual(codigo, 2)
            carga.assert_not_called()
        for extra in ([], ["--escribir", "--base", "gestion_prueba"]):  # simular y la copia siguen igual
            codigo, carga = correr(REAL, *extra)
            self.assertRegex(carga.call_args.args[1]["id"], r"^copia-[0-9]+$")

    def test_comando_remoto(self):
        a = gcom.validar("escritor_archivo", {"payload": {"propuesta": REAL}, "escribir": True}, CFG)
        argv = gcom.armar("escritor_archivo", a, python="p", aqui="/x", config="c", archivo="f")[0]
        self.assertIn("--escribir", argv)
        self.assertNotIn("--base", argv)
        for payload in ({"propuesta": propuesta()}, {}, {"propuesta": None}):
            with self.assertRaises(gcom.ErrorComando):
                gcom.validar("escritor_archivo", {"payload": payload, "escribir": True}, CFG)
        argv = gcom.armar("deshacer", gcom.validar("deshacer", {"carga_id": "real-5"}, CFG), python="p", aqui="/x", config="c")[0]
        self.assertEqual(argv[2:4], ["--deshacer", "real-5"])
        self.assertNotIn("--base", argv)
        self.assertNotIn("--confirmar", argv)
        for malo in ({"carga_id": "copia-5"}, {"carga_id": 5}, {"carga_id": "real-5", "base": "gestion_prueba"}, {"carga_id": "real-5; x"}):
            with self.assertRaises(gcom.ErrorComando):
                gcom.validar("deshacer", malo, CFG)


class DeshacerEnReal(unittest.TestCase):
    ESCRITO = {"clase": "cotizacion", "presupuestos": [1], "presupuestos_x_clientes": [2], "items_presupuesto": [3],
               "conceptos_presupuestos": [4], "conceptos_x_items_presupuesto": [5], "huella": "h"}

    def deshacer(self, carga_id, escrito, base=None):
        ultimo = {"evento": "cargada", "escrito": escrito}
        with mock.patch.object(ge, "diario_ultimo", return_value=ultimo) as diario, \
                mock.patch.object(ge, "cola_leer", return_value={"estado": "cargada", "resultado": {"escrito": escrito}}) as cola, \
                mock.patch.object(ge, "conectar_garro", side_effect=ge.ErrorDeshacer("llego", "")) as con:
            return ge.deshacer(CFG, carga_id, False, base), diario, cola, con

    def test_manda_el_diario_de_la_base_real(self):
        r, diario, cola, con = self.deshacer("real-5", self.ESCRITO)
        self.assertEqual(r["codigo"], "llego")
        self.assertEqual(diario.call_args.args[2], "gestion")
        cola.assert_not_called()
        con.assert_called_once_with(CFG, solo_lectura=True, base=None)

    def test_con_la_escritura_real_apagada_solo_informa(self):
        apagada = {**CFG, "CARGAS_REAL": "0"}
        with mock.patch.object(ge, "diario_ultimo", return_value={"evento": "cargada", "escrito": self.ESCRITO}), \
                mock.patch.object(ge, "conectar_garro", side_effect=ge.ErrorDeshacer("llego", "")) as con:
            self.assertEqual(ge.deshacer(apagada, "real-5", True)["codigo"], "apagada")
            con.assert_not_called()
            self.assertEqual(ge.deshacer(apagada, "real-5", False)["codigo"], "llego")
            self.assertEqual(ge.deshacer(CFG, "real-5", True)["codigo"], "llego")
            self.assertEqual(ge.deshacer(apagada, "copia-5", True, "gestion_prueba")["codigo"], "llego")

    def test_toma_las_filas_antes_de_comparar(self):
        cur = mock.MagicMock()
        cur.fetchone.return_value = None  # corta en «no existe», justo después de los bloqueos
        con = mock.MagicMock()
        con.cursor.return_value = cur
        with mock.patch.object(ge, "diario_ultimo", return_value={"evento": "cargada", "escrito": self.ESCRITO}), \
                mock.patch.object(ge, "verificar_estructura"), mock.patch.object(ge, "conectar_garro", return_value=con):
            self.assertEqual(ge.deshacer(CFG, "real-5", True)["codigo"], "no_existe")
        sqls = [c.args[0] for c in cur.execute.call_args_list]
        self.assertEqual(sqls[0], ge.LOCK_TABLAS_COTIZACION)
        for tabla, sql in zip(gct.TABLAS_ESCRITO, sqls[1:]):
            self.assertTrue(f'"{tabla}"' in sql and sql.endswith("FOR UPDATE"), sql)
        con.commit.assert_not_called()

    def test_lo_demas_sigue_rechazado(self):
        compra = {"clase": "compra", "comprobantes_compras": [1], "huella": "h"}
        for carga_id, escrito in ((7, self.ESCRITO), ("real-5", compra)):
            with self.subTest(carga_id=carga_id):
                r, _, _, con = self.deshacer(carga_id, escrito)
                self.assertEqual(r["codigo"], "solo_copia")
                con.assert_not_called()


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
