"""Tests de la comparación de órdenes de pago (comparar_pagos.py): sin base ni red. Datos inventados."""

import copy
import unittest
from datetime import datetime

import comparar_pagos as cp
import garro_escritor as ge
import garro_pagos as gp
from test_garro_pagos import AHORA, mixto, propuesta, ref_base


def plan_de(p=None, **ref):
    return gp.planificar(p or propuesta(), ref_base(**ref), AHORA)


def leido(plan: gp.Plan, base_id: int, operario: int | None = None, **cambios_pago) -> dict:
    """Lo que `leer_pago` devolvería para una orden de pago con las filas de ese plan."""
    pago = {"id_pago": base_id, **plan.pago, **cambios_pago}
    if operario is not None:
        pago["fk_id_operario"] = operario
    filas = {"pagos": [pago]}
    for m in plan.medios:
        medio = {gp.COLUMNAS[m["tabla"]][0]: base_id + 1000, **m["fila"]}
        clave = ge.CLAVE_DEL_MEDIO[m["medio"]]
        filas[m["tabla"]] = [medio]
        filas[m["tabla_vinculo"]] = [{gp.COLUMNAS[m["tabla_vinculo"]][0]: base_id + 2000, "fk_id_pago": base_id, clave: base_id + 1000, **m["vinculo"]}]
    filas["asientos_contables"] = [{"id_asiento_contable": base_id + 3000, **plan.asiento["fila"], "fk_id_pago": base_id,
                                    "fk_id_operario": pago["fk_id_operario"]}]
    movimientos = [{"id_asiento_contable_movimiento": base_id + 4000 + i, "fk_id_asiento_contable": base_id + 3000, **m}
                   for i, m in enumerate(plan.asiento["movimientos"])]
    imputaciones = [{"id_pago_en_comprobante_compra": base_id + 5000, "fk_id_pago": base_id, **i} for i in plan.imputaciones]
    return {"filas": filas, "movimientos": movimientos, "imputaciones": imputaciones, "otras": {}}


class Comparar(unittest.TestCase):
    def test_lo_que_difiere_por_naturaleza_no_es_una_diferencia(self):
        humano = leido(plan_de(mixto(), siguiente_nro_pago=5, siguiente_grupo=9, operario_id=7), 110, operario=7)
        humano["filas"]["pagos"][0]["fec_pago"] = datetime(2026, 11, 20, 10, 0, 0)
        humano["filas"]["pagos"][0]["fec_carga_pago"] = datetime(2026, 11, 20, 10, 1, 5)
        humano["filas"]["efectivo_medio_de_pago"][0]["fecha"] = datetime(2026, 11, 20, 10, 0, 0)
        humano["filas"]["movimientos_cuentas_bancarias"][0]["fec_movimiento_cuenta_bancaria"] = datetime(2026, 11, 20, 10, 0, 0)
        humano["filas"]["asientos_contables"][0]["fec_asiento_contable"] = datetime(2026, 11, 20, 10, 0, 0)
        humano["filas"]["asientos_contables"][0]["des_asiento_contable"] = "ORDEN DE PAGO 0001-00000005 OTRA RAZON"
        bot = leido(plan_de(mixto()), 600, operario=9)
        r = cp.comparar(humano, bot)
        self.assertEqual((r["problemas"], r["inesperadas"]), ([], 0), [l for l in r["lineas"] if l[4] == "DISTINTA"])
        estados = {(t, c): e for t, c, _, _, e in r["lineas"]}
        self.assertEqual(estados[("pagos", "fk_id_operario")], "ESPERADA")
        self.assertEqual(estados[("pagos", "nro_pago")], "ESPERADA")
        self.assertEqual(estados[("pagos", "fk_id_tipo_pago")], "IGUAL")
        self.assertEqual(estados[("pagos", "nro_suc_pago")], "IGUAL")
        self.assertEqual(estados[("movimientos_cuentas_bancarias", "fk_id_plan_de_cuenta")], "IGUAL")

    def test_cualquier_otra_columna_distinta_se_marca(self):
        humano = leido(plan_de(mixto()), 110, operario=7)
        for tabla, filas in humano["filas"].items():
            for columna in gp.COLUMNAS[tabla][1:]:
                if columna in cp.ESPERADAS or columna in cp.CLAVES_ENTRE_FILAS:
                    continue
                valor = filas[0][columna]
                bot = leido(plan_de(mixto()), 600, operario=7)
                bot["filas"][tabla][0][columna] = (not valor) if isinstance(valor, bool) else "x" if valor is None else \
                    valor + 1 if isinstance(valor, (int, float)) else str(valor) + "x"
                r = cp.comparar(humano, bot)
                with self.subTest(tabla=tabla, columna=columna):
                    self.assertEqual(r["inesperadas"], 1, [l for l in r["lineas"] if l[4] != "IGUAL"])
                    self.assertTrue(any(l[:2] == (tabla, columna) and l[4] == "DISTINTA" for l in r["lineas"]))

    def test_los_movimientos_del_asiento_tienen_que_ser_del_mismo_lado_y_cuenta(self):
        humano = leido(plan_de(mixto()), 110)
        for cambio in ({"fk_id_plan_de_cuenta": 90}, {"es_debe": False, "es_haber": True}, {"obs_asiento_contable_movimiento": "x"}):
            bot = leido(plan_de(mixto()), 600)
            bot["movimientos"][0 if "es_debe" in cambio else 1].update(cambio)
            self.assertGreaterEqual(cp.comparar(humano, bot)["inesperadas"], 1, cambio)
        bot = leido(plan_de(mixto()), 600)
        bot["movimientos"].reverse()
        self.assertGreaterEqual(cp.comparar(humano, bot)["inesperadas"], 1)

    def test_un_asiento_del_bot_que_no_cierra_es_inesperado_y_el_de_la_persona_es_informativo(self):
        humano = leido(plan_de(), 110)
        bot = leido(plan_de(), 600)
        bot["movimientos"][1]["imp_asiento_contable_movimiento"] += 1
        r = cp.comparar(humano, bot)
        self.assertEqual(r["inesperadas"], 1)
        r = cp.comparar(bot, humano)   # al revés: el roto es el de la persona
        self.assertEqual(r["inesperadas"], 0)
        self.assertTrue(any(l[4] == "INFORMATIVA" for l in r["lineas"]))

    def test_reglas_de_forma_del_bot(self):
        humano = leido(plan_de(mixto()), 110)
        casos = (
            ("fec_carga_pago", lambda b: b["filas"]["pagos"][0].update(fec_carga_pago=datetime(2020, 1, 1))),
            ("efectivo.fecha", lambda b: b["filas"]["efectivo_medio_de_pago"][0].update(fecha=datetime(2020, 1, 1))),
            ("fec_movimiento", lambda b: b["filas"]["movimientos_cuentas_bancarias"][0].update(fec_movimiento_cuenta_bancaria=datetime(2020, 1, 1))),
            ("asiento.fecha", lambda b: b["filas"]["asientos_contables"][0].update(fec_asiento_contable=datetime(2020, 1, 1))),
            ("asiento.operario", lambda b: b["filas"]["asientos_contables"][0].update(fk_id_operario=999)),
            ("imp_neto", lambda b: b["imputaciones"][0].update(imp_neto_pago_en_comprobante_compra=0)),
            ("es_saldo", lambda b: b["imputaciones"][0].update(es_saldo_pago_anterior=True)),
        )
        for nombre, cambiar in casos:
            bot = leido(plan_de(mixto()), 600)
            cambiar(bot)
            r = cp.comparar(humano, bot)
            with self.subTest(nombre):
                self.assertGreaterEqual(r["inesperadas"], 1)
        # en la persona esas mismas reglas son informativas: no cuentan
        persona = leido(plan_de(mixto()), 110)
        persona["imputaciones"][0]["imp_neto_pago_en_comprobante_compra"] = 0
        persona["imputaciones"][0]["imp_pago_en_comprobante_compra"] += 0   # el importe sigue igual
        r = cp.comparar(persona, leido(plan_de(mixto()), 600))
        self.assertEqual(r["inesperadas"], 0)
        self.assertTrue(any(l[4] == "INFORMATIVA" for l in r["lineas"]))

    def test_problemas_que_impiden_comparar(self):
        ok = leido(plan_de(), 110)
        transf = leido(plan_de(propuesta(medios=[{"medio": "transferencia", "importe": 121000.0, "cuenta_bancaria_id": 11}])), 600)
        self.assertIn("No se pueden comparar", cp.comparar(ok, transf)["problemas"][0])
        self.assertIn("efectivo", cp.comparar(ok, transf)["problemas"][0])
        sin_pago = copy.deepcopy(ok)
        sin_pago["filas"]["pagos"] = []
        self.assertTrue(any("No existe el pago de la persona" in p for p in cp.comparar(sin_pago, leido(plan_de(), 600))["problemas"]))
        sin_medio = copy.deepcopy(ok)
        sin_medio["filas"]["efectivo_medio_de_pago_en_pagos"] = []
        self.assertTrue(any("no tiene ningún medio" in p for p in cp.comparar(leido(plan_de(), 600), sin_medio)["problemas"]))
        sin_asiento = copy.deepcopy(ok)
        sin_asiento["filas"]["asientos_contables"] = []
        self.assertTrue(any("exactamente un asiento" in p for p in cp.comparar(sin_asiento, leido(plan_de(), 600))["problemas"]))
        doble = copy.deepcopy(ok)
        doble["filas"]["pagos"] = doble["filas"]["pagos"] * 2
        self.assertTrue(any("2 filas en pagos" in p for p in cp.comparar(leido(plan_de(), 600), doble)["problemas"]))
        con_cheque = copy.deepcopy(ok)
        con_cheque["otras"] = {"cheques_en_pagos": 1}
        p = cp.comparar(con_cheque, leido(plan_de(), 600))["problemas"]
        self.assertTrue(any("cheques_en_pagos" in x for x in p))

    def test_un_texto_libre_solo_se_muestra_por_su_forma(self):
        self.assertEqual(cp.forma_de_texto(None), "NULL")
        self.assertEqual(cp.forma_de_texto(""), "''")
        self.assertEqual(cp.forma_de_texto("DATO PRIVADO"), "texto(12)")
        self.assertEqual(cp.mostrar("obs_pago", "secreto"), "texto(7)")
        self.assertEqual(cp.mostrar("des_asiento_contable", "ORDEN DE PAGO 0001-00000005 X"), "texto(29)")
        self.assertEqual(cp.mostrar("imp_efectivo_medio_de_pago", 5.0), "5.0")


class CompararOtroMedio(unittest.TestCase):
    def nc(self, base_id, descripcion="NC 9-990", tipo="nota_credito", **ref):
        p = propuesta(medios=[{"medio": "otro", "importe": 121000.0, "descripcion": descripcion}], imputacion={"modo": "automatica"},
                      referencia={"tipo": tipo, "punto_venta": 9, "numero": 990})
        return leido(plan_de(p, **ref), base_id, operario=7)

    def test_la_nota_del_bot_contra_la_de_una_persona_con_otra_descripcion_no_es_una_diferencia(self):
        humano = self.nc(110, descripcion="NOTA DE CREDITO", tipo="recibo")   # así la cargan las personas
        r = cp.comparar(humano, self.nc(600))
        self.assertEqual((r["problemas"], r["inesperadas"]), ([], 0), [l for l in r["lineas"] if l[4] == "DISTINTA"])
        estados = {(t, c): e for t, c, _, _, e in r["lineas"]}
        self.assertEqual(estados[("otro_medio_de_pago", "des_otro_medio_de_pago")], "ESPERADA")
        self.assertEqual(estados[("otro_medio_de_pago_en_pagos", "fk_id_caja")], "IGUAL")
        self.assertTrue(any("haber a la cuenta 198 (bot)" in l[1] and l[4] == "IGUAL" for l in r["lineas"]))
        self.assertEqual(cp.mostrar("des_otro_medio_de_pago", "NC 9-990"), "texto(8)")

    def test_el_haber_en_otra_cuenta_la_caja_distinta_o_la_descripcion_vacia_son_inesperados(self):
        humano = self.nc(110)
        casos = (
            ("haber 199", lambda b: b["movimientos"][1].update(fk_id_plan_de_cuenta=199)),
            ("caja 2", lambda b: b["filas"]["otro_medio_de_pago_en_pagos"][0].update(fk_id_caja=2)),
            ("descripcion con espacio", lambda b: b["filas"]["otro_medio_de_pago"][0].update(des_otro_medio_de_pago="NC ")),
            ("descripcion de 201", lambda b: b["filas"]["otro_medio_de_pago"][0].update(des_otro_medio_de_pago="x" * 201)),
        )
        for nombre, cambiar in casos:
            bot = self.nc(600)
            cambiar(bot)
            with self.subTest(nombre):
                self.assertGreaterEqual(cp.comparar(humano, bot)["inesperadas"], 1)

    def test_la_regla_de_la_caja_es_solo_del_otro_medio(self):
        humano, bot = leido(plan_de(), 110), leido(plan_de(), 600)
        bot["filas"]["efectivo_medio_de_pago_en_pagos"][0]["fk_id_caja"] = 2
        r = cp.comparar(humano, bot)
        self.assertEqual(r["inesperadas"], 1)     # la diferencia de columna, sin una segunda regla de forma
        self.assertFalse(any("fk_id_caja == 1" in l[1] for l in r["lineas"]))

    def test_no_se_compara_una_nota_con_un_pago_en_efectivo(self):
        r = cp.comparar(leido(plan_de(), 110), self.nc(600))
        self.assertIn("No se pueden comparar", r["problemas"][0])
        self.assertIn("otro", r["problemas"][0])

    def test_lee_el_otro_medio_con_su_vinculo(self):
        import test_garro_escritor as tge
        esperado = self.nc(110)
        guion = [("FROM public.pagos WHERE", [tuple(esperado["filas"]["pagos"][0][c] for c in gp.COLUMNAS["pagos"])])]
        for medio, tabla in cp.MEDIOS.items():
            vinc = cp.VINCULOS[medio]
            guion.append((f"FROM public.{vinc} WHERE", [tuple(esperado["filas"][vinc][0][c] for c in gp.COLUMNAS[vinc])] if esperado["filas"].get(vinc) else []))
            guion.append((f"FROM public.{tabla} WHERE", [tuple(esperado["filas"][tabla][0][c] for c in gp.COLUMNAS[tabla])] if esperado["filas"].get(tabla) else []))
        guion += [("FROM public.asientos_contables WHERE", [tuple(esperado["filas"]["asientos_contables"][0][c] for c in gp.COLUMNAS["asientos_contables"])]),
                  ("FROM public.asientos_contables_movimientos WHERE", [tuple(m[c] for c in gp.COLUMNAS["asientos_contables_movimientos"]) for m in esperado["movimientos"]]),
                  ("FROM public.pagos_en_comprobantes_compras WHERE", []), ("information_schema.columns", [("otro_medio_de_pago_en_pagos",)])]
        leido_ = cp.leer_pago(tge.CursorGuion(guion), 110)
        self.assertEqual(leido_["filas"]["otro_medio_de_pago"], esperado["filas"]["otro_medio_de_pago"])
        self.assertEqual(leido_["otras"], {})
        self.assertEqual(cp.comparar(leido_, esperado)["problemas"], [])


class LeerPago(unittest.TestCase):
    def test_lee_las_filas_con_sus_columnas_y_cuenta_lo_que_cuelga(self):
        import test_garro_escritor as tge
        plan = plan_de(mixto())
        esperado = leido(plan, 110)
        esperado["filas"].update({"otro_medio_de_pago": [], "otro_medio_de_pago_en_pagos": []})   # el pago no tiene otro medio
        guion = [("FROM public.pagos WHERE", [tuple(esperado["filas"]["pagos"][0][c] for c in gp.COLUMNAS["pagos"])])]
        for medio, tabla in cp.MEDIOS.items():
            vinc = cp.VINCULOS[medio]
            guion.append((f"FROM public.{vinc} WHERE", [tuple(esperado["filas"][vinc][0][c] for c in gp.COLUMNAS[vinc])] if esperado["filas"][vinc] else []))
            guion.append((f"FROM public.{tabla} WHERE", [tuple(esperado["filas"][tabla][0][c] for c in gp.COLUMNAS[tabla])] if esperado["filas"][tabla] else []))
        guion += [("FROM public.asientos_contables WHERE", [tuple(esperado["filas"]["asientos_contables"][0][c] for c in gp.COLUMNAS["asientos_contables"])]),
                  ("FROM public.asientos_contables_movimientos WHERE",
                   [tuple(m[c] for c in gp.COLUMNAS["asientos_contables_movimientos"]) for m in esperado["movimientos"]]),
                  ("FROM public.pagos_en_comprobantes_compras WHERE",
                   [tuple(i[c] for c in gp.COLUMNAS["pagos_en_comprobantes_compras"]) for i in esperado["imputaciones"]]),
                  ("information_schema.columns", [("pagos_en_comprobantes_compras",), ("recibos_en_pagos",), ("cheques_en_pagos",)]),
                  ('FROM public."recibos_en_pagos"', [(0,)]), ('FROM public."cheques_en_pagos"', [(2,)])]
        leido_ = cp.leer_pago(tge.CursorGuion(guion), 110)
        self.assertEqual(leido_["filas"], esperado["filas"])
        self.assertEqual(leido_["movimientos"], esperado["movimientos"])
        self.assertEqual(leido_["imputaciones"], esperado["imputaciones"])
        self.assertEqual(leido_["otras"], {"cheques_en_pagos": 2})
        self.assertEqual(cp.comparar(leido_, esperado)["problemas"], ["Del pago de la persona cuelgan 2 fila(s) de cheques_en_pagos: otra receta que no está relevada."])


if __name__ == "__main__":
    unittest.main()
