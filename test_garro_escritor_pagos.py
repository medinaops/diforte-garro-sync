"""Tests de la rama de órdenes de pago del escritor (garro_escritor.py): sin base ni red, con los mismos fakes que los de
compras y movimientos. Todos los datos son inventados.
"""

import json
import os
import unittest
import re
from datetime import date, datetime
from unittest import mock

import garro_cargas as gc
import garro_escritor as ge
import garro_pagos as gp
import test_garro_escritor as tge
from test_garro_pagos import AHORA, automatica, cand, comprobante, mixto, nc, otro_medio, propuesta, ref_base

IDS = {"pago": 900, "efectivo": 61, "efectivo_vinculo": 62, "banco": 71, "banco_vinculo": 72, "otro": 81, "otro_vinculo": 82, "asiento": 5000,
       "movimientos": [7001, 7002, 7003], "imputaciones": [8001, 8002]}


def plan_de(p=None, **ref):
    return gp.planificar(p or propuesta(), ref_base(**ref), AHORA)


def escrito_pago(plan, **cambios):
    """Lo que `escribir_pago` devolvería para ese plan, con ids fijos."""
    e = {t: [] for t in gp.TABLAS_ESCRITO}
    e["pagos"] = [IDS["pago"]]
    for m in plan.medios:
        e[m["tabla"]], e[m["tabla_vinculo"]] = ([IDS[m["medio"] if m["medio"] != "transferencia" else "banco"]],
                                                [IDS[(m["medio"] if m["medio"] != "transferencia" else "banco") + "_vinculo"]])
    e["asientos_contables"] = [IDS["asiento"]]
    e["asientos_contables_movimientos"] = IDS["movimientos"][:len(plan.asiento["movimientos"])]
    e["pagos_en_comprobantes_compras"] = IDS["imputaciones"][:len(plan.imputaciones)]
    e["clase"], e["nro_pago"] = "pago", plan.nro_pago
    e.update(cambios)
    return e


def guion_pago(plan, escrito, filas=None, imputadas=None, **cambios):
    """Lo que devolvería Garro si lo escrito es exactamente el plan; `filas` pisa las filas de una tabla y `cambios`, una consulta."""
    esperadas = {t: [tuple(d[c] for c in gp.COLUMNAS[t])] for t, d in ge._esperadas_pago(plan, escrito).items()}
    esperadas.update(filas or {})
    efectivo = "efectivo_medio_de_pago" in escrito and escrito["efectivo_medio_de_pago"]
    banco = escrito["movimientos_cuentas_bancarias"]
    otro = escrito["otro_medio_de_pago"]
    columnas = gp.COLUMNAS["pagos_en_comprobantes_compras"]
    imps = [tuple({"id_pago_en_comprobante_compra": i, "fk_id_pago": IDS["pago"], **x}[c] for c in columnas)
            for i, x in zip(escrito["pagos_en_comprobantes_compras"], plan.imputaciones)]
    guion = {
        "FROM efectivo_medio_de_pago_en_pagos WHERE fk_id_pago": [(escrito["efectivo_medio_de_pago_en_pagos"][0], escrito["efectivo_medio_de_pago"][0])] if efectivo else [],
        "FROM movimientos_cuenta_bancaria_en_pagos WHERE fk_id_pago": [(escrito["movimientos_cuenta_bancaria_en_pagos"][0], banco[0])] if banco else [],
        "FROM otro_medio_de_pago_en_pagos WHERE fk_id_pago": [(escrito["otro_medio_de_pago_en_pagos"][0], otro[0])] if otro else [],
        "SELECT id_asiento_contable FROM asientos_contables WHERE fk_id_pago": [(IDS["asiento"],)],
        "SELECT id_pago FROM pagos WHERE id_pago": [(IDS["pago"],)],
        "SELECT id_asiento_contable_movimiento FROM": [(i,) for i in escrito["asientos_contables_movimientos"]],
        "SELECT id_pago_en_comprobante_compra FROM pagos_en_comprobantes_compras WHERE fk_id_pago": [(i,) for i in escrito["pagos_en_comprobantes_compras"]],
        "SELECT fk_id_plan_de_cuenta, es_haber": [(m["fk_id_plan_de_cuenta"], m["es_haber"], m["imp_asiento_contable_movimiento"],
                                                   m["obs_asiento_contable_movimiento"], m["es_debe"]) for m in plan.asiento["movimientos"]],
        'FROM public."pagos_en_comprobantes_compras" WHERE': imps,
        "FROM comprobantes_compras AS c WHERE c.id_comprobante_compra = ANY": [(9001, datetime(2026, 11, 1), 1, 4, 123, 12100000, imputadas if imputadas is not None else 12100000)],
        "FROM cheques_en_pagos WHERE": [(0,)],
        "SELECT count(*) FROM pagos WHERE nro_suc_pago": [(1,)],
    }
    guion.update({f'FROM public."{t}" WHERE': rows for t, rows in esperadas.items()})
    guion.update(cambios)
    return list(guion.items())


class VerificarPago(unittest.TestCase):
    def falla(self, plan, escrito, **kw):
        with self.assertRaises(AssertionError):
            ge.verificar_pago(tge.CursorGuion(guion_pago(plan, escrito, **kw)), plan, escrito)

    def test_lo_que_coincide_con_el_plan_pasa_en_efectivo_transferencia_y_mixto(self):
        efectivo = plan_de()
        transferencia = plan_de(propuesta(medios=[{"medio": "transferencia", "importe": 121000.0, "cuenta_bancaria_id": 11}]))
        for plan in (efectivo, transferencia, plan_de(mixto()), plan_de(propuesta(imputacion={"modo": "automatica"}))):
            e = escrito_pago(plan)
            ge.verificar_pago(tge.CursorGuion(guion_pago(plan, e)), plan, e)

    def test_cualquier_columna_de_cualquier_fila_distinta_se_detecta(self):
        plan = plan_de(mixto())
        e = escrito_pago(plan)
        for tabla, filas in {t: [tuple(d[c] for c in gp.COLUMNAS[t])] for t, d in ge._esperadas_pago(plan, e).items()}.items():
            for k, columna in enumerate(gp.COLUMNAS[tabla]):
                fila = list(filas[0])
                fila[k] = tge.distinto(fila[k])
                with self.subTest(tabla=tabla, columna=columna):
                    self.falla(plan, e, filas={tabla: [tuple(fila)]})
        columnas = gp.COLUMNAS["pagos_en_comprobantes_compras"]
        base = guion_pago(plan, e)
        imp = dict(base)['FROM public."pagos_en_comprobantes_compras" WHERE'][0]
        for k, columna in enumerate(columnas):
            fila = list(imp)
            fila[k] = tge.distinto(fila[k])
            with self.subTest(tabla="imputaciones", columna=columna):
                self.falla(plan, e, **{'FROM public."pagos_en_comprobantes_compras" WHERE': [tuple(fila)]})

    def test_un_centavo_de_diferencia_en_un_importe(self):
        plan = plan_de()
        e = escrito_pago(plan)
        fila = list(dict(guion_pago(plan, e))['FROM public."efectivo_medio_de_pago" WHERE'][0])
        fila[1] += 0.01
        self.falla(plan, e, filas={"efectivo_medio_de_pago": [tuple(fila)]})
        fila[1] -= 0.01 - 0.004   # menos de medio centavo no es una diferencia
        ge.verificar_pago(tge.CursorGuion(guion_pago(plan, e, filas={"efectivo_medio_de_pago": [tuple(fila)]})), plan, e)

    def test_la_fila_no_esta_o_hay_mas_de_una(self):
        plan = plan_de()
        e = escrito_pago(plan)
        fila = dict(guion_pago(plan, e))['FROM public."pagos" WHERE'][0]
        self.falla(plan, e, filas={"pagos": []})
        self.falla(plan, e, filas={"pagos": [fila, fila]})

    def test_lo_que_cuelga_del_pago_no_es_lo_escrito(self):
        plan = plan_de()
        e = escrito_pago(plan)
        self.falla(plan, e, **{"SELECT id_pago_en_comprobante_compra FROM pagos_en_comprobantes_compras WHERE fk_id_pago": [(8001,), (8002,)]})  # imputación ajena
        self.falla(plan, e, **{"SELECT id_asiento_contable FROM asientos_contables WHERE fk_id_pago": [(5000,), (5001,)]})
        self.falla(plan, e, **{"FROM movimientos_cuenta_bancaria_en_pagos WHERE fk_id_pago": [(72, 71)]})   # un medio que el plan no tenía
        self.falla(plan, e, **{"SELECT id_asiento_contable_movimiento FROM": [(7001,), (7002,), (7099,)]})

    def test_si_el_plan_era_transferencia_y_quedo_efectivo(self):
        plan = plan_de(propuesta(medios=[{"medio": "transferencia", "importe": 121000.0, "cuenta_bancaria_id": 11}]))
        e = escrito_pago(plan)
        self.falla(plan, e, **{"FROM efectivo_medio_de_pago_en_pagos WHERE fk_id_pago": [(62, 61)]})

    def test_el_asiento_se_compara_movimiento_por_movimiento(self):
        plan = plan_de(mixto())
        e = escrito_pago(plan)
        base = dict(guion_pago(plan, e))["SELECT fk_id_plan_de_cuenta, es_haber"]
        for k, valor in ((0, 90), (1, not base[0][1]), (2, base[0][2] + 0.01), (3, "x"), (4, base[0][4] is False)):
            fila = list(base[0])
            fila[k] = valor
            with self.subTest(columna=k):
                self.falla(plan, e, **{"SELECT fk_id_plan_de_cuenta, es_haber": [tuple(fila)] + base[1:]})
        self.falla(plan, e, **{"SELECT fk_id_plan_de_cuenta, es_haber": list(reversed(base))})   # otro orden
        self.falla(plan, e, **{"SELECT fk_id_plan_de_cuenta, es_haber": base[:-1]})              # falta un haber
        ambos = list(base[0])
        ambos[4] = ambos[1] = True                                                               # debe y haber a la vez
        self.falla(plan, e, **{"SELECT fk_id_plan_de_cuenta, es_haber": [tuple(ambos)] + base[1:]})

    def test_cheque_otro_medio_o_nota_de_credito_colgados(self):
        plan = plan_de()
        self.falla(plan, escrito_pago(plan), **{"FROM cheques_en_pagos WHERE": [(1,)]})

    def test_numero_repetido(self):
        plan = plan_de()
        self.falla(plan, escrito_pago(plan), **{"SELECT count(*) FROM pagos WHERE nro_suc_pago": [(2,)]})
        self.falla(plan, escrito_pago(plan), **{"SELECT count(*) FROM pagos WHERE nro_suc_pago": [(0,)]})

    def test_un_comprobante_sobrepagado(self):
        plan = plan_de()
        self.falla(plan, escrito_pago(plan), imputadas=12100002)
        e = escrito_pago(plan)
        ge.verificar_pago(tge.CursorGuion(guion_pago(plan, e, imputadas=12100001)), plan, e)   # un centavo se tolera


class EscribirPago(tge.Base):
    class CursorIds(tge.CursorFalso):
        def __init__(self):
            super().__init__()
            self.n = 100

        def fetchone(self):
            self.n += 1
            return (self.n,)

    def test_orden_de_las_tablas_y_claves_entre_filas(self):
        cur = self.CursorIds()
        plan = plan_de(mixto())
        e = ge.escribir_pago(cur, plan)
        tablas = [s.split('INSERT INTO public."')[1].split('"')[0] for s, _ in cur.sentencias]
        self.assertEqual(tablas, ["pagos", "efectivo_medio_de_pago", "efectivo_medio_de_pago_en_pagos", "movimientos_cuentas_bancarias",
                                  "movimientos_cuenta_bancaria_en_pagos", "asientos_contables", "asientos_contables_movimientos",
                                  "asientos_contables_movimientos", "asientos_contables_movimientos", "pagos_en_comprobantes_compras"])
        self.assertEqual((e["pagos"], e["efectivo_medio_de_pago"], e["efectivo_medio_de_pago_en_pagos"]), ([101], [102], [103]))
        self.assertEqual((e["clase"], e["nro_pago"]), ("pago", 102101))
        vinculo = dict(zip(gp.COLUMNAS["efectivo_medio_de_pago_en_pagos"][1:], cur.sentencias[2][1]))
        self.assertEqual(vinculo, {"fk_id_pago": 101, "fk_id_efectivo_medio_de_pago": 102, "fk_id_caja": 1})
        vinculo = dict(zip(gp.COLUMNAS["movimientos_cuenta_bancaria_en_pagos"][1:], cur.sentencias[4][1]))
        self.assertEqual(vinculo, {"fk_id_pago": 101, "fk_id_movimiento_cuenta_bancaria": 104, "fk_id_caja": 1})
        asiento = dict(zip(gp.COLUMNAS["asientos_contables"][1:], cur.sentencias[5][1]))
        self.assertEqual(asiento["fk_id_pago"], 101)
        self.assertTrue(all(dict(zip(gp.COLUMNAS["asientos_contables_movimientos"][1:], s[1]))["fk_id_asiento_contable"] == 106
                            for s in cur.sentencias[6:9]))
        imputacion = dict(zip(gp.COLUMNAS["pagos_en_comprobantes_compras"][1:], cur.sentencias[9][1]))
        self.assertEqual((imputacion["fk_id_pago"], imputacion["fk_id_comprobante_compra"]), (101, 9001))

    def test_sin_imputaciones_no_inserta_ninguna(self):
        cur = self.CursorIds()
        e = ge.escribir_pago(cur, plan_de(propuesta(imputacion={"modo": "automatica"}), candidatos=[]))
        self.assertEqual(e["pagos_en_comprobantes_compras"], [])
        self.assertEqual(len(cur.sentencias), 1 + 2 + 1 + 2)


class _Flujo(tge.Base):
    """Lo común de los tests del flujo de una orden de pago (sin tests propios)."""


    CFG = {"GARRO_BASE": "real"}

    def carga(self, p=None, dep=None, **kw):
        payload = {"propuesta": p if p is not None else propuesta(), "total_pesos": 121000.0}
        c = {"id": 41, "clave": "p1", "modo": "real", "retomada": False, "payload": payload, **kw}
        if dep is not None:
            c["dependencia"] = dep
        return c

    def correr(self, en_seco, *, carga=None, ref=None, verificar=None, commit=None, extra=(), ref_efecto=None):
        con = mock.MagicMock()
        if commit is not None:
            con.commit.side_effect = commit
        plan = plan_de()
        escrito = escrito_pago(plan)
        parches = [
            mock.patch.object(ge, "conectar_garro", return_value=con),
            mock.patch.object(ge, "verificar_estructura", return_value={}),
            mock.patch.object(ge, "leer_referencias_pago", return_value=ref or ref_base(), side_effect=ref_efecto),
            mock.patch.object(ge, "escribir_pago", return_value={**escrito, "huella": None}),
            mock.patch.object(ge, "verificar_pago", side_effect=verificar),
            mock.patch.object(ge, "huella", return_value="h"),
            mock.patch.object(ge, "leer_referencias"), mock.patch.object(ge, "leer_referencias_movimiento"),
            *extra,
        ]
        mocks = [p.start() for p in parches]
        self.addCleanup(lambda: [p.stop() for p in reversed(parches)])
        r = ge.cargar_una(self.CFG, carga or self.carga(), en_seco=en_seco, ahora=AHORA)
        return r, con, dict(zip(("conectar", "estructura", "refs", "escribir", "verificar", "huella"), mocks))


class FlujoDePago(_Flujo):
    def test_en_seco_solo_lee_y_devuelve_el_plan(self):
        r, con, m = self.correr(True)
        self.assertEqual(r["estado"], "simulada")
        self.assertEqual((r["plan"]["clase"], r["plan"]["modo"], r["plan"]["asiento"]), ("pago", "comprobante", True))
        m["escribir"].assert_not_called()
        con.commit.assert_not_called()
        con.rollback.assert_called()
        self.assertEqual(m["conectar"].call_args.kwargs["solo_lectura"], True)
        self.assertNotIn("LOCK", " ".join(c.args[0] for c in con.cursor.return_value.execute.call_args_list))
        self.assertFalse(os.path.exists(ge.DIARIO))

    def test_real_bloquea_las_tablas_de_pagos_usa_su_receta_y_anota_el_numero_antes_de_escribir(self):
        orden = []
        r, con, m = self.correr(False, extra=[mock.patch.object(ge, "diario_escribir", side_effect=lambda *a, **k: orden.append(a[0])),
                                              ])
        self.assertEqual((r["estado"], r["clase"], r["pago_id"], r["nro_suc_pago"], r["nro_pago"]), ("cargada", "pago", 900, 1, 102101))
        self.assertEqual(r["imputaciones"], [{"comprobante_id": 9001, "importe": 121000.0}])
        self.assertEqual((r["a_favor"], r["duplicado_de"]), (0.0, None))
        self.assertEqual(r["escrito"]["huella"], "h")
        self.assertEqual(m["estructura"].call_args.args[1:], (gp.COLUMNAS_BASE, gp.TIPOS_BASE))   # sin otro medio no se exigen sus tablas
        sentencias = [c.args[0] for c in con.cursor.return_value.execute.call_args_list]
        self.assertEqual(sentencias, [ge.LOCK_TABLAS_PAGO])
        self.assertEqual(ge.LOCK_TABLAS_PAGO, "LOCK TABLE pagos, asientos_contables, pagos_en_comprobantes_compras, comprobantes_compras "
                                              "IN SHARE ROW EXCLUSIVE MODE")
        m["refs"].assert_called_once()
        con.commit.assert_called_once()
        self.assertEqual(orden, ["intento", "cargada"])

    def test_el_diario_guarda_el_intento_con_el_numero_y_el_total_antes_de_escribir(self):
        antes = []
        extra = [mock.patch.object(ge, "escribir_pago", side_effect=lambda cur, plan: antes.append(
            [json.loads(l) for l in open(ge.DIARIO, encoding="utf-8")]) or {**escrito_pago(plan_de()), "huella": None})]
        r, _, _ = self.correr(False, extra=extra)
        self.assertEqual(r["estado"], "cargada")
        (intento,) = antes[0]
        self.assertEqual((intento["evento"], intento["nro_pago"], intento["total"]), ("intento", 102101, 121000.0))
        eventos = [json.loads(l) for l in open(ge.DIARIO, encoding="utf-8")]
        self.assertEqual([e["evento"] for e in eventos], ["intento", "cargada"])
        self.assertEqual(eventos[1]["escrito"]["nro_pago"], 102101)

    def test_un_rechazo_del_planificador_no_escribe_ni_confirma(self):
        for cambio, codigo in (({"importe": 0}, "importe"), ({"requiere_revision": True}, "requiere_revision"),
                               ({"imputacion": {"modo": "a_cuenta"}}, "modo_no_habilitado"), ({"fecha": "2026-12-05"}, "fecha")):
            r, con, m = self.correr(False, carga=self.carga(propuesta(**cambio)))
            self.assertEqual((r["estado"], r["codigo"]), ("rechazada", codigo))
            m["escribir"].assert_not_called()
            con.commit.assert_not_called()
            con.rollback.assert_called()

    def test_comprobante_ya_pago_o_con_saldo_menor(self):
        for saldo, codigo in ((0.0, "factura_ya_paga"), (100.0, "saldo_menor_al_pago")):
            ref = ref_base(objetivo={"id": 9001, "tipo": 1, "suc": 4, "nro": 123, "total": 121000.0, "saldo": saldo})
            r, _, m = self.correr(False, ref=ref)
            self.assertEqual((r["estado"], r["codigo"]), ("rechazada", codigo))
            m["escribir"].assert_not_called()

    def test_posible_duplicado_sin_confirmar_se_rechaza_con_el_detalle_para_preguntar(self):
        anterior = {"id": 1700, "nro": 102090, "fecha": datetime(2026, 11, 28, 9, 30), "importe": 121000.4}
        r, con, m = self.correr(False, ref=ref_base(pagos_parecidos=[anterior]))
        self.assertEqual((r["estado"], r["codigo"]), ("rechazada", "posible_duplicado"))
        self.assertEqual(r["detalle"], {"id": 1700, "nro": 102090, "fecha": "2026-11-28", "importe": 121000.4})
        self.assertIn("28/11/2026", r["motivo"])
        m["escribir"].assert_not_called()
        con.commit.assert_not_called()
        self.assertFalse(os.path.exists(ge.DIARIO))

    def test_un_rechazo_sin_detalle_no_lo_trae(self):
        r, _, _ = self.correr(False, carga=self.carga(propuesta(importe=0)))
        self.assertNotIn("detalle", r)

    def test_con_confirmacion_se_carga_y_el_resultado_informa_el_pago_anterior(self):
        anterior = {"id": 1700, "nro": 102090, "fecha": datetime(2026, 11, 28, 9, 30), "importe": 121000.4}
        r, con, m = self.correr(False, carga=self.carga(propuesta(confirmar_duplicado=True)), ref=ref_base(pagos_parecidos=[anterior]))
        self.assertEqual(r["estado"], "cargada")
        self.assertEqual(r["duplicado_de"]["id"], 1700)
        m["escribir"].assert_called_once()
        con.commit.assert_called_once()

    def test_sobrante_en_la_automatica_se_carga_con_a_favor(self):
        ref = ref_base(candidatos=[cand(1, 10, 40000.0), cand(2, 12, 30000.25)])
        r, con, m = self.correr(False, carga=self.carga(automatica()), ref=ref)
        self.assertEqual(r["estado"], "cargada")
        self.assertEqual(r["a_favor"], 50999.75)
        self.assertEqual(r["imputaciones"], [{"comprobante_id": 1, "importe": 40000.0}, {"comprobante_id": 2, "importe": 30000.25}])
        con.commit.assert_called_once()

    def test_orden_dudoso_de_la_automatica_se_rechaza(self):
        ref = ref_base(candidatos=[cand(1, 10, 100000.0, tipo=1), cand(2, 10, 100000.0, tipo=5)])
        r, _, m = self.correr(False, carga=self.carga(automatica()), ref=ref)
        self.assertEqual((r["estado"], r["codigo"]), ("rechazada", "orden_dudoso"))
        m["escribir"].assert_not_called()

    def test_si_la_verificacion_falla_hace_rollback_y_no_confirma(self):
        r, con, m = self.correr(False, verificar=AssertionError("el importe no coincide"))
        self.assertEqual((r["estado"], r["codigo"]), ("error", "excepcion"))
        con.commit.assert_not_called()
        con.rollback.assert_called()

    def test_un_commit_que_falla_es_incierto_y_no_se_resuelve(self):
        r, _, _ = self.correr(False, commit=RuntimeError("se cortó"))
        self.assertEqual((r["estado"], r["codigo"]), ("indeterminado", "commit_incierto"))

    def test_garro_ocupado_vuelve_a_la_cola_y_no_escribe(self):
        r, con, m = self.correr(False, ref_efecto=tge.ErrE("lock", "55P03"))
        self.assertEqual((r["estado"], r["codigo"]), ("pendiente", "ocupado"))
        m["escribir"].assert_not_called()
        con.commit.assert_not_called()

    def test_la_estructura_de_pagos_rota_frena_los_pagos_y_no_las_compras_ni_los_movimientos(self):
        def estructura(cur, columnas=None, tipos=None):
            if columnas is gp.COLUMNAS_BASE:
                raise ge.ErrorEstructura("cambió pagos")
            return {}
        r, con, m = self.correr(False, extra=[mock.patch.object(ge, "verificar_estructura", side_effect=estructura)])
        self.assertEqual((r["estado"], r["codigo"]), ("error", "estructura"))
        m["escribir"].assert_not_called()
        with mock.patch.object(ge, "conectar_garro", return_value=mock.MagicMock()), \
                mock.patch.object(ge, "verificar_estructura", side_effect=estructura), \
                mock.patch.object(ge, "leer_referencias", return_value=tge.ref_base()):
            r = ge.cargar_una(self.CFG, {"id": 5, "modo": "en_seco", "payload": tge.carga_base()}, en_seco=True, ahora=tge.AHORA)
        self.assertEqual(r["estado"], "simulada")
        with mock.patch.object(ge, "conectar_garro", return_value=mock.MagicMock()), \
                mock.patch.object(ge, "verificar_estructura", side_effect=estructura), \
                mock.patch.object(ge, "leer_referencias_movimiento", return_value=tge.ref_mov()):
            r = ge.cargar_una(self.CFG, {"id": 6, "modo": "en_seco", "payload": {"propuesta": tge.propuesta_mov()}}, en_seco=True, ahora=tge.AHORA_MOV)
        self.assertEqual(r["estado"], "simulada")

    def test_la_estructura_de_compras_rota_no_frena_los_pagos(self):
        def estructura(cur, columnas=None, tipos=None):
            if columnas is None:
                raise ge.ErrorEstructura("cambió comprobantes_compras")
            return {}
        r, _, _ = self.correr(True, extra=[mock.patch.object(ge, "verificar_estructura", side_effect=estructura)])
        self.assertEqual(r["estado"], "simulada")

    def test_la_clase_viene_de_la_cola_o_de_la_propuesta_y_tiene_que_coincidir(self):
        p = propuesta()
        del p["clase"]
        r, _, _ = self.correr(True, carga=self.carga(p, clase="pago"))
        self.assertEqual(r["plan"]["clase"], "pago")
        for propuesta_mala, cola in ((propuesta(), "compra"), (propuesta(), "movimiento_fondo"), (tge.propuesta_mov(), "pago")):
            with mock.patch.object(ge, "conectar_garro") as conectar:
                r = ge.cargar_una(self.CFG, {"id": 1, "modo": "real", "clase": cola, "payload": {"propuesta": propuesta_mala}}, en_seco=False)
            self.assertEqual((r["estado"], r.get("codigo")), ("rechazada", "clase"))
            conectar.assert_not_called()


class DependenciaDeUnPago(_Flujo):
    """«Aprobar y pagar»: el pago depende de la carga de una compra nueva."""

    def dep(self, estado="cargada", modo="real", **kw):
        return {"id": 30, "estado": estado, "modo": modo, "comprobante_id": 9001, "total_plan": 121000.0, **kw}

    def propuesta_dep(self, **kw):
        return propuesta(imputacion={"modo": "comprobante", "origen_compra": "n8n:77"}, **kw)

    def test_compra_rechazada_revisar_o_con_error_el_pago_no_se_carga(self):
        for estado in ("rechazada", "revisar", "error", "pendiente", "indeterminado", "deshecha", None):
            with self.subTest(estado=estado):
                r, con, m = self.correr(False, carga=self.carga(self.propuesta_dep(), dep=self.dep(estado)))
                self.assertEqual((r["estado"], r["codigo"]), ("rechazada", "compra_no_cargada"))
                m["escribir"].assert_not_called()
                con.commit.assert_not_called()

    def test_compra_cargada_solo_vale_si_se_cargo_en_real(self):
        for modo in ("en_seco", None, "otro"):
            r, _, m = self.correr(False, carga=self.carga(self.propuesta_dep(), dep=self.dep(modo=modo)))
            self.assertEqual((r["estado"], r["codigo"]), ("rechazada", "compra_no_cargada"), modo)
            m["escribir"].assert_not_called()
        r, con, m = self.correr(False, carga=self.carga(self.propuesta_dep(), dep=self.dep()))
        self.assertEqual(r["estado"], "cargada")
        self.assertEqual(m["refs"].call_args.args[-1], self.dep())    # el comprobante sale de la dependencia
        con.commit.assert_called_once()

    def test_compra_cargada_pero_sin_comprobante_en_el_programa(self):
        r, _, m = self.correr(False, carga=self.carga(self.propuesta_dep(), dep=self.dep()), ref=ref_base(objetivo=None))
        self.assertEqual((r["estado"], r["codigo"]), ("rechazada", "compra_no_cargada"))
        m["escribir"].assert_not_called()

    def test_compra_simulada_el_pago_se_simula_contra_el_total_del_plan_y_nunca_escribe(self):
        dep = self.dep("simulada", modo="en_seco", comprobante_id=None)
        objetivo = ge.objetivo_virtual(self.propuesta_dep(), dep)
        self.assertEqual((objetivo["total"], objetivo["saldo"]), (121000.0, 121000.0))
        r, con, m = self.correr(False, carga=self.carga(self.propuesta_dep(), dep=dep), ref=ref_base(objetivo=objetivo))
        self.assertEqual(r["estado"], "simulada")
        self.assertEqual(r["plan"]["imputado"], 121000.0)
        self.assertIn("solo se simuló", r["aviso"])
        m["escribir"].assert_not_called()
        con.commit.assert_not_called()
        self.assertEqual(m["conectar"].call_args.kwargs["solo_lectura"], True)
        self.assertNotIn("LOCK", " ".join(c.args[0] for c in con.cursor.return_value.execute.call_args_list))
        self.assertFalse(os.path.exists(ge.DIARIO))

    def test_compra_simulada_con_un_total_menor_al_pago_se_rechaza(self):
        dep = self.dep("simulada", modo="en_seco", comprobante_id=None, total_plan=100000.0)
        r, _, m = self.correr(False, carga=self.carga(self.propuesta_dep(), dep=dep),
                              ref=ref_base(objetivo=ge.objetivo_virtual(self.propuesta_dep(), dep)))
        self.assertEqual((r["estado"], r["codigo"]), ("rechazada", "saldo_menor_al_pago"))

    def test_sin_total_del_plan_no_hay_objetivo(self):
        for total in (None, 0, -5, "x", True):
            self.assertIsNone(ge.objetivo_virtual(self.propuesta_dep(), {"estado": "simulada", "total_plan": total}))
        r, _, _ = self.correr(False, carga=self.carga(self.propuesta_dep(), dep=self.dep("simulada", total_plan=None)),
                              ref=ref_base(objetivo=None))
        self.assertEqual((r["estado"], r["codigo"]), ("rechazada", "compra_no_cargada"))

    def test_la_dependencia_puede_venir_en_el_payload(self):
        c = self.carga(self.propuesta_dep())
        c["payload"]["dependencia"] = self.dep("rechazada")
        r, _, _ = self.correr(False, carga=c)
        self.assertEqual(r["codigo"], "compra_no_cargada")
        self.assertIsNone(ge.dependencia_de({}, {}))
        self.assertIsNone(ge.dependencia_de({"dependencia": "x"}, {}))

    def test_con_origen_de_compra_y_sin_dependencia_nunca_se_paga_suelto(self):
        # La compra nunca se encoló (camino de los 30 minutos): el pago no se planifica ni como automática.
        for imputacion in ({"modo": "comprobante", "origen_compra": "n8n:77"}, {"modo": "automatica", "origen_compra": "n8n:77"}):
            r, con, m = self.correr(False, carga=self.carga(propuesta(imputacion=imputacion)), ref=ref_base(candidatos=[cand(1, 10, 500000.0)]))
            self.assertEqual((r["estado"], r["codigo"]), ("rechazada", "compra_no_cargada"))
            m["escribir"].assert_not_called()
            con.commit.assert_not_called()

    def test_el_resultado_simulado_marca_el_numero_como_propuesto(self):
        r, _, _ = self.correr(True)
        self.assertEqual((r["simulado"], r["nro_pago_propuesto"]), (True, 102101))
        self.assertNotIn("nro_pago", r)
        r, _, _ = self.correr(False)    # el real trae pago_id y nro_pago a nivel raíz
        self.assertEqual((r["pago_id"], r["nro_pago"]), (900, 102101))
        self.assertNotIn("simulado", r)
        self.assertNotIn("nro_pago_propuesto", r)

    def test_la_pasada_no_pisa_el_aviso_del_pago_simulado_por_una_compra_simulada(self):
        res = mock.MagicMock()
        cola = [{"id": 1, "modo": "real", "clase": "pago"}]
        with mock.patch.object(ge, "cola_tomar", side_effect=lambda c: cola.pop(0) if cola else None), \
                mock.patch.object(ge, "cargar_una", return_value={"estado": "simulada", "aviso": "de la compra", "plan": {}}), \
                mock.patch.object(ge, "cola_resolver", res):
            ge.pasada({"CARGAS": "1"})
        self.assertEqual(res.call_args.args[3]["aviso"], "de la compra")


class ReferenciasDePago(tge.Base):
    def cursor(self, **filas):
        guion = {
            "FROM proveedores WHERE id_proveedor": [(500, "Proveedor de Prueba S.A.", True)],
            "FROM operarios": [(77,)],
            "FROM cajas": [(1, True)],
            "FROM cuentas_bancarias": [(11, True, 109)],
            "FROM information_schema.columns WHERE table_schema = 'public'": [(1,)],
            "FROM planes_de_cuentas_config": [(89, 4)],
            "max(nro_pago)": [(102100 + 1,)],
            "max(nro_grupo_asiento_contable)": [(301,)],
            "c.estado_comprobante_compra = 'activo'": [],
            "FROM pagos AS p WHERE p.fk_id_proveedor": [],
        }
        guion.update(filas)
        return tge.CursorGuion(list(guion.items()))

    def leer(self, p, cur=None, dep=None):
        cur = cur or self.cursor()
        return ge.leer_referencias_pago(cur, p, AHORA, {}, {"asientos_contables.des_asiento_contable": 90}, dep), cur

    def test_lo_basico(self):
        ref, cur = self.leer(mixto())
        self.assertEqual(ref.proveedor, {"id": 500, "razon_social": "Proveedor de Prueba S.A.", "activo": True})
        self.assertEqual((ref.operario_id, ref.caja, ref.cuenta_bancaria), (77, {"id": 1, "habilitada": True}, {"id": 11, "activa": True, "plan": 109}))
        self.assertEqual((ref.cuenta_proveedores, ref.cuenta_efectivo, ref.siguiente_nro_pago, ref.siguiente_grupo), (89, 4, 102101, 301))
        self.assertEqual(ref.largos, {"asientos_contables.des_asiento_contable": 90})
        sql_nro, params_nro = next(c for c in cur.consultas if "max(nro_pago)" in c[0])
        self.assertEqual(params_nro, (1,))
        sql_grupo, params_grupo = next(c for c in cur.consultas if "max(nro_grupo" in c[0])
        self.assertEqual(params_grupo, (datetime(2026, 11, 1), datetime(2026, 12, 1)))   # el mes de la fecha del pago

    def test_el_grupo_de_asiento_es_el_del_mes_de_la_fecha_pedida(self):
        _, cur = self.leer(propuesta(fecha="2026-10-31"))
        _, params = next(c for c in cur.consultas if "max(nro_grupo" in c[0])
        self.assertEqual(params, (datetime(2026, 10, 1), datetime(2026, 11, 1)))
        _, cur = self.leer(propuesta(fecha="2026-12-02"))
        _, params = next(c for c in cur.consultas if "max(nro_grupo" in c[0])
        self.assertEqual(params, (datetime(2026, 12, 1), datetime(2027, 1, 1)))

    def test_proveedor_inexistente_o_inactivo(self):
        ref, cur = self.leer(propuesta(), cur=self.cursor(**{"FROM proveedores WHERE id_proveedor": []}))
        self.assertIsNone(ref.proveedor)
        self.assertFalse(any("pagos AS p" in c[0] or "estado_comprobante_compra" in c[0] for c in cur.consultas))   # sin proveedor no se busca nada
        ref, _ = self.leer(propuesta(), cur=self.cursor(**{"FROM proveedores WHERE id_proveedor": [(500, "X", None)]}))
        self.assertFalse(ref.proveedor["activo"])   # solo un verdadero cuenta

    def test_efectivo_sin_cuenta_bancaria_no_la_consulta(self):
        ref, cur = self.leer(propuesta())
        self.assertIsNone(ref.cuenta_bancaria)
        self.assertFalse(any("FROM cuentas_bancarias" in c[0] for c in cur.consultas))

    def test_la_cuenta_de_efectivo_sale_de_la_columna_por_su_nombre(self):
        ref, cur = self.leer(propuesta())
        sql, params = next(c for c in cur.consultas if "information_schema.columns" in c[0])
        self.assertIn("column_name = 'fk_id_plan_de_cuenta_efectivo'", sql)
        self.assertTrue(any("SELECT fk_id_plan_de_cuenta_proveedor, fk_id_plan_de_cuenta_efectivo FROM planes_de_cuentas_config" in c[0] for c in cur.consultas))
        ref, cur = self.leer(propuesta(), cur=self.cursor(**{"FROM information_schema.columns WHERE table_schema = 'public'": []}))
        self.assertEqual((ref.cuenta_proveedores, ref.cuenta_efectivo), (None, None))     # sin la columna, frena con config_contable
        self.assertFalse(any("FROM planes_de_cuentas_config" in c[0] for c in cur.consultas))
        ref, _ = self.leer(propuesta(), cur=self.cursor(**{"FROM planes_de_cuentas_config": [(89, 4), (90, 5)]}))
        self.assertEqual((ref.cuenta_proveedores, ref.cuenta_efectivo), (None, None))

    def test_dos_usuarios_del_bot_o_ninguno(self):
        for filas in ([], [(1,), (2,)]):
            ref, _ = self.leer(propuesta(), cur=self.cursor(**{"FROM operarios": filas}))
            self.assertIsNone(ref.operario_id)

    def test_comprobante_a_pagar_lleva_el_saldo_completo_menos_lo_imputado(self):
        fila = (9001, datetime(2026, 11, 1), 1, 4, 123, 12100000, 2100000)
        ref, cur = self.leer(propuesta(), cur=self.cursor(**{"c.estado_comprobante_compra = 'activo'": [fila]}))
        self.assertEqual(ref.objetivo, {"id": 9001, "fecha": datetime(2026, 11, 1), "tipo": 1, "suc": 4, "nro": 123,
                                        "total": 121000.0, "saldo": 100000.0})
        sql, params = next(c for c in cur.consultas if "estado_comprobante_compra" in c[0])
        self.assertEqual(params, (500, 9001, [1, 5]))
        for texto in ("imp_int_item_comprobante_compra", "regimenes_especiales_x_comprobantes_compras", "estado_comprobante_compra = 'activo'",
                      "genera_cta_cte IS TRUE", "fk_id_proveedor = %s", "pagos_en_comprobantes_compras"):
            self.assertIn(texto, sql)

    def test_el_comprobante_de_la_dependencia_manda_sobre_el_de_la_propuesta(self):
        p = propuesta(imputacion=comprobante(comprobante_id=9999))
        _, cur = self.leer(p, dep={"estado": "cargada", "modo": "real", "comprobante_id": 9001})
        _, params = next(c for c in cur.consultas if "estado_comprobante_compra" in c[0])
        self.assertEqual(params[1], 9001)
        ref, cur = self.leer(p, dep={"estado": "cargada", "modo": "real", "comprobante_id": None})
        self.assertIsNone(ref.objetivo)
        self.assertFalse(any("estado_comprobante_compra" in c[0] for c in cur.consultas))

    def test_comprobante_que_no_es_unico_o_no_existe(self):
        for filas in ([], [(9001, datetime(2026, 11, 1), 1, 4, 123, 1, 0)] * 2):
            ref, _ = self.leer(propuesta(), cur=self.cursor(**{"c.estado_comprobante_compra = 'activo'": filas}))
            self.assertIsNone(ref.objetivo)

    def test_con_una_compra_simulada_no_se_consulta_ningun_comprobante(self):
        p = propuesta(imputacion={"modo": "comprobante", "origen_compra": "n8n:7"})
        ref, cur = self.leer(p, dep={"estado": "simulada", "modo": "en_seco", "total_plan": 50000.5})
        self.assertEqual((ref.objetivo["total"], ref.objetivo["saldo"]), (50000.5, 50000.5))
        self.assertFalse(any("estado_comprobante_compra" in c[0] for c in cur.consultas))

    def test_candidatos_de_la_automatica_sin_notas_de_credito_y_con_saldo_positivo(self):
        filas = [(1, datetime(2026, 10, 1), 1, 4, 10, 10000, 0), (2, datetime(2026, 10, 2), 5, 1, 3, 5000, 5000),
                 (3, datetime(2026, 10, 3), 1, 4, 11, 7000, 2000)]
        ref, cur = self.leer(automatica(), cur=self.cursor(**{"c.estado_comprobante_compra = 'activo'": filas}))
        self.assertEqual([(c["id"], c["saldo"]) for c in ref.candidatos], [(1, 100.0), (3, 50.0)])
        sql, params = next(c for c in cur.consultas if "estado_comprobante_compra" in c[0])
        self.assertEqual(params, (500, [2, 4, 14]))
        self.assertIsNone(ref.objetivo)

    def test_pagos_parecidos_del_proveedor_en_la_ventana_de_dias(self):
        fila = (1700, 102090, datetime(2026, 11, 28, 9, 30), 121000.4)
        ref, cur = self.leer(propuesta(), cur=self.cursor(**{"FROM pagos AS p WHERE p.fk_id_proveedor": [fila, (1701, 5, datetime(2026, 11, 29), None)]}))
        self.assertEqual(ref.pagos_parecidos, [{"id": 1700, "nro": 102090, "fecha": datetime(2026, 11, 28, 9, 30), "importe": 121000.4},
                                               {"id": 1701, "nro": 5, "fecha": datetime(2026, 11, 29), "importe": None}])
        _, params = next(c for c in cur.consultas if "FROM pagos AS p WHERE p.fk_id_proveedor" in c[0])
        self.assertEqual(params, (500, date(2026, 11, 28), date(2026, 12, 2)))

    def test_sin_fecha_valida_no_hay_numero_de_grupo_ni_parecidos(self):
        ref, cur = self.leer(propuesta(fecha="mañana"))
        self.assertEqual((ref.siguiente_grupo, ref.pagos_parecidos), (None, []))
        self.assertFalse(any("max(nro_grupo" in c[0] for c in cur.consultas))

    def test_clase_del_pago_en_las_clases_de_la_cola(self):
        self.assertIn("pago", ge.CLASES_DE_LA_COLA)
        self.assertEqual(ge.CLASES_SIN_PAGO, ("compra", "movimiento_fondo"))
        for t in gp.COLUMNAS:
            self.assertIn(t, ge.COLUMNAS_TODAS)


class RetomadaDePago(tge.Base):
    CFG = {"GARRO_BASE": "b"}

    def carga(self, **kw):
        return {"id": 8, "clave": "p", "modo": "real", "retomada": True,
                "payload": {"propuesta": propuesta(), "total_pesos": 121000.0}, **kw}

    def con(self, **filas):
        guion = {"FROM operarios": [(77,)], "FROM pagos AS p WHERE": [], "FROM pagos_en_comprobantes_compras": [(9001, 121000.0)]}
        guion.update(filas)
        cur = tge.CursorGuion(list(guion.items()))
        con = mock.MagicMock()
        con.cursor.return_value = cur
        return con, cur

    def buscar(self, carga=None, **filas):
        con, cur = self.con(**filas)
        carga = carga or self.carga()
        with mock.patch.object(ge, "conectar_garro", return_value=con):
            return ge._buscar_pago_propio(self.CFG, carga, carga["payload"]["propuesta"], None, "b"), cur

    def con_intento(self, nro=102101, carga_id=8, base="b"):
        ge.diario_escribir("intento", {"id": carga_id, "clave": "p"}, base, total=121000.0, nro_pago=nro)

    def retomar(self, busqueda=None, **kw):
        with mock.patch.object(ge, "_buscar_pago_propio", busqueda or mock.MagicMock(return_value=(None, True, {}))) as buscar, \
                mock.patch.object(ge, "_buscar_lo_propio") as de_compras, \
                mock.patch.object(ge, "conectar_garro", side_effect=RuntimeError("no llega")) as conectar:
            r = ge.cargar_una(self.CFG, self.carga(**kw), en_seco=False)
        return r, buscar, de_compras, conectar

    def test_corte_entre_el_commit_y_el_diario_se_busca_por_el_numero_del_intento(self):
        self.con_intento()
        (res, cur) = self.buscar(**{"FROM pagos AS p WHERE": [(900, 102101)]})
        self.assertEqual(res[:2], (900, True))
        self.assertEqual(res[2], {"nro_suc_pago": 1, "nro_pago": 102101, "imputaciones": [{"comprobante_id": 9001, "importe": 121000.0}], "a_favor": 0.0})
        sql, params = next(c for c in cur.consultas if "FROM pagos AS p WHERE" in c[0])
        self.assertEqual(params, (500, 77, 1, 102101))
        self.assertIn("p.nro_pago = %s", sql)
        self.assertNotIn("fec_pago::date", sql)
        self.assertIn("p.fk_id_operario = %s", sql)

    def test_el_numero_tambien_sale_del_evento_cargada(self):
        ge.diario_escribir("cargada", {"id": 8, "clave": "p"}, "b", escrito={"pagos": [900], "nro_pago": 102150})
        _, cur = self.buscar()
        _, params = next(c for c in cur.consultas if "FROM pagos AS p WHERE" in c[0])
        self.assertEqual(params[-1], 102150)

    def test_sin_diario_se_busca_por_proveedor_usuario_fecha_y_total_en_centavos(self):
        (res, cur) = self.buscar(**{"FROM pagos AS p WHERE": [(900, 102101)]})
        self.assertEqual(res[:2], (900, True))
        sql, params = next(c for c in cur.consultas if "FROM pagos AS p WHERE" in c[0])
        self.assertEqual(params, (500, 77, 1, date(2026, 11, 30), 12100000))
        self.assertIn("p.fec_pago::date = %s", sql)
        self.assertIn("round(sum(m.imp) * 100)", sql)

    def test_dos_iguales_van_a_revisar(self):
        (res, _) = self.buscar(**{"FROM pagos AS p WHERE": [(900, 102101), (901, 102102)]})
        self.assertEqual(res[:2], (None, True))
        self.assertEqual(res[2]["problema"], "varios")
        self.assertIn("ids 900, 901", res[2]["motivo"])
        self.con_intento()
        r, _, _, _ = self.retomar(mock.MagicMock(return_value=res))
        self.assertEqual((r["estado"], r["codigo"]), ("revisar", "varios_propios"))

    def test_nada_encontrado_es_conclusivo(self):
        self.assertEqual(self.buscar()[0], (None, True, {}))

    def test_un_pago_que_el_diario_da_por_escrito_por_otra_carga_no_es_propio(self):
        ge.diario_escribir("cargada", {"id": 3, "clave": "otra"}, "b", escrito={"pagos": [900], "nro_pago": 102101})
        ge.diario_escribir("cargada", {"id": 4, "clave": "otra"}, "otra_base", escrito={"pagos": [901]})
        (res, _) = self.buscar(**{"FROM pagos AS p WHERE": [(900, 102101)]})
        self.assertEqual(res, (None, True, {}))
        (res, _) = self.buscar(**{"FROM pagos AS p WHERE": [(901, 102102)]})   # el de otra base no cuenta
        self.assertEqual(res[:2], (901, True))
        ge.diario_escribir("cargada", {"id": 8, "clave": "p"}, "b", escrito={"pagos": [902]})   # el propio de esta carga sí
        (res, _) = self.buscar(**{"FROM pagos AS p WHERE": [(902, 102103)]})
        self.assertEqual(res[:2], (902, True))

    def test_huella_distinta_va_a_revisar_con_el_id_del_pago(self):
        plan = plan_de()
        e = {**escrito_pago(plan), "huella": "vieja"}
        ge.diario_escribir("cargada", {"id": 8, "clave": "p"}, "b", escrito=e)
        with mock.patch.object(ge, "huella", return_value="nueva"):
            (res, _) = self.buscar(**{"FROM pagos AS p WHERE": [(900, 102101)]})
        self.assertEqual((res[0], res[1], res[2]["problema"]), (900, True, "huella"))
        r, _, _, _ = self.retomar(mock.MagicMock(return_value=res))
        self.assertEqual((r["estado"], r["codigo"], r["pago_id"]), ("revisar", "huella_distinta", 900))
        with mock.patch.object(ge, "huella", return_value="vieja"):    # con la misma huella es «ya cargada»
            (res, _) = self.buscar(**{"FROM pagos AS p WHERE": [(900, 102101)]})
        self.assertEqual(res[:2], (900, True))
        self.assertNotIn("problema", res[2])

    def test_un_diario_ilegible_va_a_revisar(self):
        ge.diario_escribir("cargada", {"id": 8, "clave": "p"}, "b", escrito={"pagos": ["x"], "huella": "h"})
        (res, _) = self.buscar(**{"FROM pagos AS p WHERE": [(900, 102101)]})
        self.assertEqual((res[0], res[2]["problema"]), (900, "huella"))

    def test_encontrada_es_cargada_recuperada_con_lo_que_la_cola_necesita(self):
        self.con_intento()
        extra = {"nro_suc_pago": 1, "nro_pago": 102101, "imputaciones": [{"comprobante_id": 9001, "importe": 121000.0}], "a_favor": 0.0}
        r, buscar, de_compras, conectar = self.retomar(mock.MagicMock(return_value=(900, True, extra)))
        buscar.assert_called_once()
        de_compras.assert_not_called()
        conectar.assert_not_called()
        self.assertEqual((r["estado"], r["clase"], r["pago_id"], r["recuperada"], r["nro_pago"], r["a_favor"]), ("cargada", "pago", 900, True, 102101, 0.0))
        self.assertEqual(r["imputaciones"], extra["imputaciones"])
        self.assertNotIn("comprobante_id", r)

    def test_con_el_pago_a_cuenta_el_a_favor_es_todo_el_importe(self):
        (res, _) = self.buscar(**{"FROM pagos AS p WHERE": [(900, 102101)], "FROM pagos_en_comprobantes_compras": []})
        self.assertEqual((res[2]["imputaciones"], res[2]["a_favor"]), ([], 121000.0))

    def test_sin_diario_y_sin_nada_en_el_programa_se_planifica_de_nuevo(self):
        r, buscar, _, conectar = self.retomar()
        buscar.assert_called_once()
        conectar.assert_called()      # siguió al planificador (la conexión falsa falla: en una retomada eso es «indeterminado»)
        self.assertEqual(r["estado"], "indeterminado")

    def test_un_intento_sin_resultado_y_sin_nada_en_el_programa_no_se_replanifica(self):
        self.con_intento()
        r, _, _, conectar = self.retomar()
        self.assertEqual((r["estado"], r["codigo"]), ("indeterminado", "intento_sin_resultado"))
        conectar.assert_not_called()

    def test_el_diario_dice_que_se_escribio_y_ya_no_esta_no_se_reescribe(self):
        ge.diario_escribir("cargada", {"id": 8, "clave": "p"}, "b", escrito={"pagos": [900], "nro_pago": 102101})
        r, _, _, conectar = self.retomar()
        self.assertEqual((r["estado"], r["codigo"]), ("indeterminado", "escrita_y_ya_no_esta"))
        conectar.assert_not_called()

    def test_deshecha_y_ya_no_esta_se_planifica_de_nuevo(self):
        self.con_intento()
        ge.diario_escribir("cargada", {"id": 8, "clave": "p"}, "b", escrito={"pagos": [900]})
        ge.diario_escribir("deshecha", {"id": 8, "clave": "p"}, "b", escrito={"pagos": [900]})
        _, _, _, conectar = self.retomar()
        conectar.assert_called()

    def test_busqueda_que_falla_o_inconclusa_es_indeterminada(self):
        for busqueda, codigo in ((mock.MagicMock(side_effect=RuntimeError("sin red")), "busqueda_fallida"),
                                 (mock.MagicMock(return_value=(None, False, {})), "busqueda_inconclusa")):
            r, _, _, conectar = self.retomar(busqueda)
            self.assertEqual((r["estado"], r["codigo"]), ("indeterminado", codigo))
            conectar.assert_not_called()

    def test_una_retomada_de_una_carga_en_seco_no_busca(self):
        _, buscar, _, _ = self.retomar(modo="en_seco")
        buscar.assert_not_called()

    def test_no_se_puede_buscar_sin_proveedor_o_sin_fecha_y_total_ni_con_usuario_ambiguo(self):
        c = self.carga()
        for propuesta_mala, total in ((propuesta(proveedor_garro=None), 121000.0), (propuesta(fecha="mañana"), 121000.0), (propuesta(), None)):
            c["payload"] = {"propuesta": propuesta_mala, "total_pesos": total}
            with mock.patch.object(ge, "conectar_garro") as conectar:
                self.assertEqual(ge._buscar_pago_propio(self.CFG, c, propuesta_mala, None, "b"), (None, False, {}))
            conectar.assert_not_called()
        for operarios in ([], [(1,), (2,)]):
            self.assertEqual(self.buscar(**{"FROM operarios": operarios})[0], (None, False, {}))
        self.con_intento()    # con el número anotado no hace falta la fecha ni el total
        c["payload"] = {"propuesta": propuesta(fecha="mañana"), "total_pesos": None}
        (res, _) = self.buscar(carga=c, **{"FROM pagos AS p WHERE": [(900, 102101)]})
        self.assertEqual(res[:2], (900, True))


class CursorDeshacer(tge.CursorGuion):
    """CursorGuion que además cuenta las filas borradas por cada DELETE (la cantidad de ids pedidos)."""

    def __init__(self, guion):
        super().__init__(guion)
        self.rowcount = 0
        self.borrados = []

    def execute(self, sql, params=None):
        if sql.startswith("DELETE"):
            self.consultas.append((sql, params))
            self.rowcount = len(params[0])
            self.borrados.append(sql.split('"')[1])
            return
        super().execute(sql, params)


class DeshacerPago(tge.Base):
    CFG = {"GARRO_BASE": "real"}
    COPIA = "gestion_prueba_x"

    def preparar(self, plan=None, *, escrito_extra=None, operario=77, fila_pago=None, colgadas=None, huella_actual="H", **cambios):
        plan = plan or plan_de(mixto())
        e = {**escrito_pago(plan), "huella": "H", **(escrito_extra or {})}
        ge.diario_escribir("cargada", {"id": "copia-1", "clave": "k"}, self.COPIA, escrito=e)
        guion = dict(guion_pago(plan, escrito_pago(plan)))
        guion.update({"SELECT fk_id_operario FROM pagos WHERE id_pago": [(operario,)] if fila_pago is None else fila_pago,
                      "FROM operarios": [(77,)], "FOR UPDATE": [], "LOCK TABLE": []})
        guion.update(cambios)
        cur = CursorDeshacer(list(guion.items()))
        con = mock.MagicMock()
        con.cursor.return_value = cur
        parches = [mock.patch.object(ge, "conectar_garro", return_value=con), mock.patch.object(ge, "verificar_estructura", return_value={}),
                   mock.patch.object(ge, "huella", return_value=huella_actual),
                   mock.patch.object(ge, "_filas_colgadas_pago", return_value=colgadas or [])]
        mocks = [p.start() for p in parches]
        self.addCleanup(lambda: [p.stop() for p in reversed(parches)])
        return con, cur, mocks

    def deshacer(self, confirmar=False):
        return ge.deshacer(self.CFG, "copia-1", confirmar, self.COPIA)

    def test_sin_confirmar_solo_informa(self):
        con, cur, _ = self.preparar()
        r = self.deshacer()
        self.assertEqual((r["estado"], r["pago_id"]), ("sin_confirmar", 900))
        self.assertEqual(r["borraria"]["pagos"], 1)
        self.assertEqual(r["borraria"]["asientos_contables_movimientos"], 3)
        self.assertEqual(cur.borrados, [])
        con.commit.assert_not_called()

    def test_confirmado_borra_en_el_orden_inverso_con_el_lock_y_deja_el_diario(self):
        con, cur, _ = self.preparar()
        r = self.deshacer(True)
        self.assertEqual((r["estado"], r["pago_id"]), ("deshecha", 900))
        self.assertEqual(cur.borrados, ["pagos_en_comprobantes_compras", "asientos_contables_movimientos", "asientos_contables",
                                        "movimientos_cuenta_bancaria_en_pagos", "movimientos_cuentas_bancarias",
                                        "efectivo_medio_de_pago_en_pagos", "efectivo_medio_de_pago", "pagos"])
        self.assertTrue(any(c[0] == ge.LOCK_TABLAS_PAGO for c in cur.consultas))
        self.assertTrue(any("FOR UPDATE" in c[0] for c in cur.consultas))
        con.commit.assert_called_once()
        self.assertEqual(ge.diario_ultimo("copia-1", ("deshecha",), self.COPIA)["evento"], "deshecha")

    def test_una_imputacion_ajena_hecha_despues_se_niega(self):
        # Garro (o una persona) imputó el pago a otra compra: la fila de pagos_en_comprobantes_compras no es nuestra.
        con, cur, _ = self.preparar(**{"SELECT id_pago_en_comprobante_compra FROM pagos_en_comprobantes_compras WHERE fk_id_pago": [(8001,), (8099,)]})
        r = self.deshacer(True)
        self.assertEqual((r["estado"], r["codigo"]), ("rechazada", "modificado"))
        self.assertIn("pagos_en_comprobantes_compras", r["motivo"])
        self.assertEqual(cur.borrados, [])
        con.commit.assert_not_called()

    def test_una_imputacion_nuestra_que_ya_no_esta_tambien_se_niega(self):
        _, _, _ = self.preparar(**{"SELECT id_pago_en_comprobante_compra FROM pagos_en_comprobantes_compras WHERE fk_id_pago": []})
        self.assertEqual(self.deshacer(True)["codigo"], "modificado")

    def test_huella_distinta_se_niega(self):
        con, cur, _ = self.preparar(huella_actual="otra")
        r = self.deshacer(True)
        self.assertEqual((r["estado"], r["codigo"]), ("rechazada", "modificado"))
        self.assertEqual(cur.borrados, [])

    def test_filas_colgadas_de_otras_tablas_se_niegan(self):
        con, cur, _ = self.preparar(colgadas=["recibos_en_pagos.fk_id_pago"])
        r = self.deshacer(True)
        self.assertEqual((r["estado"], r["codigo"]), ("rechazada", "dependencias"))
        self.assertIn("del pago 900", r["motivo"])
        self.assertEqual(cur.borrados, [])

    def test_no_es_del_bot_o_ya_no_existe(self):
        self.preparar(operario=5)
        self.assertEqual(self.deshacer(True)["codigo"], "no_es_del_bot")

    def test_el_pago_ya_no_existe(self):
        self.preparar(fila_pago=[])
        self.assertEqual(self.deshacer(True)["codigo"], "no_existe")

    def test_un_borrado_que_toca_otra_cantidad_de_filas_no_se_confirma(self):
        con, cur, _ = self.preparar()
        original = cur.execute

        def execute(sql, params=None):
            original(sql, params)
            if sql.startswith("DELETE") and 'FROM public."efectivo_medio_de_pago_en_pagos"' in sql:
                cur.rowcount = 0
        cur.execute = execute
        r = self.deshacer(True)
        self.assertEqual((r["estado"], r["codigo"]), ("error", "excepcion"))
        con.commit.assert_not_called()
        con.rollback.assert_called()

    def test_la_estructura_de_pagos_rota_se_niega(self):
        self.preparar()
        with mock.patch.object(ge, "verificar_estructura", side_effect=ge.ErrorEstructura("cambió pagos")) as v:
            r = self.deshacer(True)
        self.assertEqual((r["estado"], r["codigo"]), ("error", "estructura"))
        self.assertEqual(v.call_args.args[1:], (gp.COLUMNAS_BASE, gp.TIPOS_BASE))


class DeshacerCompraConPagoImputado(tge.Base):
    def test_la_compra_con_un_pago_del_bot_imputado_no_se_deshace(self):
        copia = "gestion_prueba_x"
        e = {t: [] for t in ge.TABLAS_ESCRITO}
        e.update({"comprobantes_compras": [10], "items_comprobantes_compras": [20], "asientos_contables": [30],
                  "asientos_contables_movimientos": [40, 41], "huella": "H"})
        ge.diario_escribir("cargada", {"id": "copia-2", "clave": "k"}, copia, escrito=e)
        guion = [("LOCK TABLE", []), ("FROM comprobantes_compras WHERE", [("activo", 77)]), ("FROM operarios", [(77,)]),
                 ("FROM information_schema.columns AS c", [("pagos_en_comprobantes_compras", "fk_id_comprobante_compra")]),
                 ("SELECT count(*) FROM public", [(1,)])]
        cur = CursorDeshacer(guion)
        con = mock.MagicMock()
        con.cursor.return_value = cur
        with mock.patch.object(ge, "conectar_garro", return_value=con), mock.patch.object(ge, "verificar_estructura", return_value={}), \
                mock.patch.object(ge, "_ids_hijos", return_value={t: sorted(v) for t, v in e.items() if t in ge.TABLAS_ESCRITO}), \
                mock.patch.object(ge, "huella", return_value="H"):
            r = ge.deshacer({"GARRO_BASE": "real"}, "copia-2", True, copia)
        self.assertEqual((r["estado"], r["codigo"]), ("rechazada", "dependencias"))
        self.assertIn("pagos_en_comprobantes_compras.fk_id_comprobante_compra", r["motivo"])
        self.assertEqual(cur.borrados, [])
        con.commit.assert_not_called()
        sql, params = next(c for c in cur.consultas if "SELECT count(*) FROM public" in c[0])
        self.assertIn("id_pago_en_comprobante_compra <> ALL(%s)", sql)   # solo cuentan las imputaciones que no escribió la propia compra
        self.assertEqual(params, [[10], [0]])


class FilasColgadasDeUnPago(tge.Base):
    def colgadas(self, columnas, cantidad, declaradas=(), plan=None):
        plan = plan or plan_de(mixto())
        e = escrito_pago(plan)
        cur = tge.CursorGuion([("FROM pg_constraint", list(declaradas)), ("information_schema.columns AS c", columnas),
                               ("SELECT count(*) FROM public", [(cantidad,)])])
        return ge._filas_colgadas_pago(cur, e), cur

    def test_busca_por_nombre_de_columna_y_por_clave_foranea_y_no_cuenta_las_filas_propias(self):
        res, cur = self.colgadas([("recibos_en_pagos", "fk_id_pago"), ("conciliaciones", "fk_id_movimiento_cuenta_bancaria_origen"),
                                  ("reversas", "fk_id_asiento_contable"), ("pagos_en_comprobantes_compras", "fk_id_pago"),
                                  ("raras", "fk_id_pago_x"), ("sueltas", "otra")], 2, declaradas=[("anticipos", "fk_pago", "pagos")])
        self.assertEqual(res, ["anticipos.fk_pago", "conciliaciones.fk_id_movimiento_cuenta_bancaria_origen", "pagos_en_comprobantes_compras.fk_id_pago",
                               "recibos_en_pagos.fk_id_pago", "reversas.fk_id_asiento_contable"])
        propia = next(c for c in cur.consultas if '"pagos_en_comprobantes_compras"' in c[0] and "SELECT count" in c[0])
        self.assertIn("id_pago_en_comprobante_compra <> ALL(%s)", propia[0])
        self.assertEqual(propia[1], [[900], [8001]])
        self.assertFalse(any('"raras"' in c[0] or '"sueltas"' in c[0] for c in cur.consultas))   # fk_id_pago_x no es fk_id_pago

    def test_sin_filas_colgadas(self):
        res, _ = self.colgadas([("recibos_en_pagos", "fk_id_pago")], 0)
        self.assertEqual(res, [])

    def test_el_asiento_de_un_pago_propio_no_es_una_dependencia(self):
        res, cur = self.colgadas([("asientos_contables_movimientos", "fk_id_asiento_contable")], 0)
        self.assertEqual(res, [])
        sql, params = cur.consultas[-1]
        self.assertIn("id_asiento_contable_movimiento <> ALL(%s)", sql)
        self.assertEqual(params, [[5000], [7001, 7002, 7003]])


class NormalizarEscritoPago(unittest.TestCase):
    def validos(self, **cambios):
        e = {**escrito_pago(plan_de(mixto())), "huella": "h"}
        e.update(cambios)
        return e

    def test_efectivo_banco_y_mixto_validos(self):
        for plan in (plan_de(), plan_de(propuesta(medios=[{"medio": "transferencia", "importe": 121000.0, "cuenta_bancaria_id": 11}])), plan_de(mixto())):
            n = ge._normalizar_escrito({**escrito_pago(plan), "huella": "h"})
            self.assertEqual((n["clase"], n["huella"], n["pagos"]), ("pago", "h", [900]))

    def test_registros_invalidos(self):
        malos = (
            {"pagos": []}, {"pagos": [900, 901]}, {"asientos_contables": []},
            {"efectivo_medio_de_pago": [], "efectivo_medio_de_pago_en_pagos": [], "movimientos_cuentas_bancarias": [],
             "movimientos_cuenta_bancaria_en_pagos": []},                                    # ningún medio
            {"efectivo_medio_de_pago_en_pagos": []},                                           # medio sin vínculo
            {"efectivo_medio_de_pago": [61, 62], "efectivo_medio_de_pago_en_pagos": [1, 2]},   # dos efectivos
            {"asientos_contables_movimientos": [7001, 7002]},                                  # movimientos que no son 1 + medios
            {"pagos_en_comprobantes_compras": [True]}, {"pagos": "x"}, {"huella": ""}, {"huella": None},
        )
        for cambio in malos:
            with self.subTest(cambio=cambio):
                with self.assertRaises(ge.ErrorDeshacer) as cm:
                    ge._normalizar_escrito(self.validos(**cambio))
                self.assertEqual(cm.exception.codigo, "escrito_invalido")

    def test_una_orden_de_pago_a_cuenta_sin_imputaciones_es_valida(self):
        n = ge._normalizar_escrito(self.validos(pagos_en_comprobantes_compras=[]))
        self.assertEqual(n["pagos_en_comprobantes_compras"], [])


class ColaConPagos(tge.Base):
    def test_toma_las_tres_clases(self):
        with mock.patch.object(ge, "_destino", return_value={"id": 1}) as destino:
            ge.cola_tomar({})
        self.assertEqual(destino.call_args.args[1], "SELECT garro.cargas_tomar(ARRAY['compra','movimiento_fondo','pago'])")

    def test_si_el_servidor_no_conoce_pago_vuelve_a_las_dos_de_siempre(self):
        llamadas = []

        def destino(cfg, sql, params=()):
            llamadas.append(sql)
            if "'pago'" in sql:
                raise tge.ErrE("clase desconocida", "22023")
            return {"id": 3}
        with mock.patch.object(ge, "_destino", side_effect=destino):
            self.assertEqual(ge.cola_tomar({}), {"id": 3})
        self.assertEqual(llamadas, ["SELECT garro.cargas_tomar(ARRAY['compra','movimiento_fondo','pago'])",
                                    "SELECT garro.cargas_tomar(ARRAY['compra','movimiento_fondo'])"])

    def test_si_tampoco_conoce_las_clases_vuelve_a_la_version_sin_argumentos(self):
        llamadas = []

        def destino(cfg, sql, params=()):
            llamadas.append(sql)
            if "'pago'" in sql:
                raise tge.ErrE("clase desconocida", "22023")
            if "ARRAY" in sql:
                raise ge.ColaSinFunciones()
            return {"id": 4}
        with mock.patch.object(ge, "_destino", side_effect=destino):
            self.assertEqual(ge.cola_tomar({}), {"id": 4})
        self.assertEqual(llamadas[-1], "SELECT garro.cargas_tomar()")
        self.assertEqual(len(llamadas), 3)

    def test_sin_la_funcion_con_clases_salta_directo_a_la_vieja(self):
        llamadas = []

        def destino(cfg, sql, params=()):
            llamadas.append(sql)
            if "ARRAY" in sql:
                raise ge.ColaSinFunciones()
            return {"id": 5}
        with mock.patch.object(ge, "_destino", side_effect=destino):
            self.assertEqual(ge.cola_tomar({}), {"id": 5})
        self.assertEqual(llamadas, ["SELECT garro.cargas_tomar(ARRAY['compra','movimiento_fondo','pago'])", "SELECT garro.cargas_tomar()"])

    def test_otro_error_no_se_esconde_ni_se_reintenta(self):
        llamadas = []

        def destino(cfg, sql, params=()):
            llamadas.append(sql)
            raise tge.ErrE("sin red", "08006")
        with mock.patch.object(ge, "_destino", side_effect=destino):
            with self.assertRaises(tge.ErrE):
                ge.cola_tomar({})
        self.assertEqual(len(llamadas), 1)

    def test_22023_dos_veces_sigue_propagando_el_error(self):
        with mock.patch.object(ge, "_destino", side_effect=tge.ErrE("clase", "22023")):
            with self.assertRaises(tge.ErrE):
                ge.cola_tomar({})

    def test_la_pasada_resuelve_un_pago_con_su_resultado(self):
        res = mock.MagicMock()
        cola = [{"id": 9, "modo": "real", "clase": "pago"}]
        resultado = {"estado": "cargada", "clase": "pago", "pago_id": 900}
        with mock.patch.object(ge, "cola_tomar", side_effect=lambda c: cola.pop(0) if cola else None), \
                mock.patch.object(ge, "cargar_una", return_value=resultado), mock.patch.object(ge, "cola_resolver", res):
            ge.pasada({"CARGAS": "1", "CARGAS_REAL": "1"})
        self.assertEqual(res.call_args.args[1:3], (9, "cargada"))


class EstructuraDePagos(tge.Base):
    def filas(self, columnas, tipos):
        pri = lambda x: x[0] if isinstance(x, tuple) else x  # noqa: E731
        return [(t, c, None, pri(tipos[t].get(c, "integer"))) for t, cols in columnas.items() for c in cols]

    def cursor(self, filas):
        class Cur(tge.CursorFalso):
            def __init__(self):
                super().__init__()
                self.resultado = []

            def execute(self, sql, params=None):
                self.resultado = filas if "information_schema" in sql else []

            def fetchall(self):
                return self.resultado
        return Cur()

    def test_columna_de_mas_de_menos_o_de_otro_tipo_y_tabla_ausente(self):
        pag = self.filas(gp.COLUMNAS, gp.TIPOS)
        ge.verificar_estructura(self.cursor(pag), gp.COLUMNAS, gp.TIPOS)
        casos = (
            (pag + [("pagos", "nueva", None, "integer")], "pagos: columnas de más nueva"),
            ([f for f in pag if f[1] != "obs_pago"], "faltan columnas obs_pago"),
            ([(t, c, l, "text" if c == "obs_pago" else d) for t, c, l, d in pag], "pagos.obs_pago: es text y se esperaba character varying"),
            ([f for f in pag if f[0] != "efectivo_medio_de_pago_en_pagos"], "efectivo_medio_de_pago_en_pagos: la tabla no existe"),
            ([f for f in pag if f[0] != "movimientos_cuenta_bancaria_en_pagos"], "movimientos_cuenta_bancaria_en_pagos: la tabla no existe"),
        )
        for filas, texto in casos:
            with self.assertRaises(ge.ErrorEstructura) as cm:
                ge.verificar_estructura(self.cursor(filas), gp.COLUMNAS, gp.TIPOS)
            self.assertIn(texto, str(cm.exception))

    def test_comprobar_estructura_incluye_las_tablas_de_pagos(self):
        def estructura(cur, columnas=None, tipos=None):
            if columnas is gp.COLUMNAS_BASE:
                raise ge.ErrorEstructura("falta pagos")
            return {}
        with mock.patch.object(ge, "conectar_garro", return_value=mock.MagicMock()), \
                mock.patch.object(ge, "verificar_estructura", side_effect=estructura):
            with self.assertRaises(ge.ErrorEstructura) as cm:
                ge.comprobar_estructura({})
        self.assertIn("Órdenes de pago: falta pagos", str(cm.exception))

    def test_comprobar_estructura_informa_las_lecturas_de_pagos(self):
        ref_c = tge.ref_base()
        rp = ref_base(siguiente_nro_pago=102101)
        with mock.patch.object(ge, "conectar_garro", return_value=mock.MagicMock()), \
                mock.patch.object(ge, "verificar_estructura", return_value={}), \
                mock.patch.object(ge, "leer_referencias", return_value=ref_c), \
                mock.patch.object(ge, "leer_referencias_movimiento", return_value=tge.ref_mov()), \
                mock.patch.object(ge, "leer_referencias_pago", return_value=rp):
            r = ge.comprobar_estructura({})
        self.assertEqual(r["ordenes_de_pago"], {"caja": True, "cuenta_bancaria": True, "cuenta_contable_del_banco_confirmada": True,
                                                "cuentas_de_configuracion": True, "cuenta_otro": True, "estructura_otro_medio": True,
                                                "proximo_numero": 102101})
        with mock.patch.object(ge, "conectar_garro", return_value=mock.MagicMock()), \
                mock.patch.object(ge, "verificar_estructura", return_value={}), \
                mock.patch.object(ge, "leer_referencias", return_value=ref_c), \
                mock.patch.object(ge, "leer_referencias_movimiento", return_value=tge.ref_mov()), \
                mock.patch.object(ge, "leer_referencias_pago", return_value=ref_base(cuenta_bancaria={"id": 11, "activa": True, "plan": 110}, cuenta_efectivo=None)):
            r = ge.comprobar_estructura({})
        self.assertFalse(r["ordenes_de_pago"]["cuenta_contable_del_banco_confirmada"])
        self.assertFalse(r["ordenes_de_pago"]["cuentas_de_configuracion"])
        with mock.patch.object(ge, "conectar_garro", return_value=mock.MagicMock()), \
                mock.patch.object(ge, "verificar_estructura", return_value={}), \
                mock.patch.object(ge, "leer_referencias", return_value=ref_c), \
                mock.patch.object(ge, "leer_referencias_movimiento", return_value=tge.ref_mov()), \
                mock.patch.object(ge, "leer_referencias_pago", return_value=ref_base(cuenta_otro=199)):
            r = ge.comprobar_estructura({})
        self.assertFalse(r["ordenes_de_pago"]["cuenta_otro"])


def plan_nc(**ref):
    return gp.planificar(nc(), ref_base(**ref), AHORA)


class PagoConOtroMedioEnElEscritor(tge.Base):
    class CursorIds(EscribirPago.CursorIds):
        pass

    # ---- escribir
    def test_escribe_las_dos_tablas_nuevas_en_su_lugar_y_el_vinculo_apunta_al_medio(self):
        cur = EscribirPago.CursorIds()
        e = ge.escribir_pago(cur, plan_nc())
        tablas = [s.split('INSERT INTO public."')[1].split('"')[0] for s, _ in cur.sentencias]
        self.assertEqual(tablas, ["pagos", "otro_medio_de_pago", "otro_medio_de_pago_en_pagos", "asientos_contables",
                                  "asientos_contables_movimientos", "asientos_contables_movimientos"])
        self.assertEqual((e["otro_medio_de_pago"], e["otro_medio_de_pago_en_pagos"]), ([102], [103]))
        self.assertEqual((e["efectivo_medio_de_pago"], e["movimientos_cuentas_bancarias"], e["pagos_en_comprobantes_compras"]), ([], [], []))
        medio = dict(zip(gp.COLUMNAS["otro_medio_de_pago"][1:], cur.sentencias[1][1]))
        self.assertEqual(medio, {"des_otro_medio_de_pago": "NC 9-990", "imp_otro_medio_de_pago": 121000.0})
        vinculo = dict(zip(gp.COLUMNAS["otro_medio_de_pago_en_pagos"][1:], cur.sentencias[2][1]))
        self.assertEqual(vinculo, {"fk_id_pago": 101, "fk_id_otro_medio_de_pago": 102, "fk_id_caja": 1})
        haber = dict(zip(gp.COLUMNAS["asientos_contables_movimientos"][1:], cur.sentencias[5][1]))
        self.assertEqual((haber["fk_id_plan_de_cuenta"], haber["es_haber"]), (198, True))

    # ---- verificar
    def verifica(self, plan, escrito, **kw):
        ge.verificar_pago(tge.CursorGuion(guion_pago(plan, escrito, **kw)), plan, escrito)

    def falla(self, plan, escrito, **kw):
        with self.assertRaises(AssertionError):
            self.verifica(plan, escrito, **kw)

    def test_un_otro_medio_propio_pasa_y_no_cuenta_como_ajeno(self):
        plan = plan_nc()
        e = escrito_pago(plan)
        self.verifica(plan, e)
        cur = tge.CursorGuion(guion_pago(plan, e))
        ge.verificar_pago(cur, plan, e)
        sql, params = next(c for c in cur.consultas if "FROM cheques_en_pagos WHERE" in c[0])
        self.assertEqual(params, (900, 900, [82], 900, 900))
        self.assertIn("id_otro_medio_de_pago_en_pago <> ALL(%s)", sql)
        conj = plan_nc(candidatos=[cand(1, 10, 50000.0), cand(2, 11, 90000.0)])
        e2 = escrito_pago(conj)
        self.verifica(conj, e2)

    def test_un_otro_medio_ajeno_colgado_del_pago_frena(self):
        plan = plan_nc()
        e = escrito_pago(plan)
        self.falla(plan, e, **{"FROM otro_medio_de_pago_en_pagos WHERE fk_id_pago": [(82, 81), (99, 98)]})
        self.falla(plan, e, **{"FROM otro_medio_de_pago_en_pagos WHERE fk_id_pago": []})            # el propio ya no está
        self.falla(plan, e, **{"FROM cheques_en_pagos WHERE": [(1,)]})                              # lo ajeno que cuenta la consulta
        # un pago sin otro medio no lee la tabla (un desfase de ella no lo frena), pero el conteo igual ve un otro medio ajeno
        efectivo = plan_de()
        cur = tge.CursorGuion(guion_pago(efectivo, escrito_pago(efectivo)))
        ge.verificar_pago(cur, efectivo, escrito_pago(efectivo))
        self.assertFalse(any("id_otro_medio_de_pago_en_pago, fk_id_otro_medio_de_pago" in c[0] for c in cur.consultas))
        _, params = next(c for c in cur.consultas if "FROM cheques_en_pagos WHERE" in c[0])
        self.assertEqual(params, (900, 900, [0], 900, 900))
        self.falla(efectivo, escrito_pago(efectivo), **{"FROM cheques_en_pagos WHERE": [(1,)]})

    def test_la_descripcion_releida_tiene_que_ser_la_del_plan_y_cada_columna_cuenta(self):
        plan = plan_nc()
        e = escrito_pago(plan)
        base = [tuple(d[c] for c in gp.COLUMNAS[t]) for t, d in ge._esperadas_pago(plan, e).items() if t == "otro_medio_de_pago"][0]
        for k, columna in enumerate(gp.COLUMNAS["otro_medio_de_pago"]):
            fila = list(base)
            fila[k] = tge.distinto(fila[k])
            with self.subTest(columna=columna):
                self.falla(plan, e, filas={"otro_medio_de_pago": [tuple(fila)]})
        self.falla(plan, e, filas={"otro_medio_de_pago": [(base[0], "NC 9-991", base[2])]})
        vinculo = [tuple(d[c] for c in gp.COLUMNAS[t]) for t, d in ge._esperadas_pago(plan, e).items() if t == "otro_medio_de_pago_en_pagos"][0]
        self.falla(plan, e, filas={"otro_medio_de_pago_en_pagos": [vinculo[:3] + (2,)]})            # otra caja

    def test_el_asiento_de_la_nota_es_debe_89_haber_198(self):
        plan = plan_nc()
        e = escrito_pago(plan)
        base = dict(guion_pago(plan, e))["SELECT fk_id_plan_de_cuenta, es_haber"]
        self.assertEqual([(c, h) for c, h, *_ in base], [(89, False), (198, True)])
        self.falla(plan, e, **{"SELECT fk_id_plan_de_cuenta, es_haber": [base[0], (4,) + base[1][1:]]})

    # ---- escrito normalizado y huella
    def test_normalizar_acepta_un_otro_medio_y_rechaza_los_registros_rotos(self):
        e = {**escrito_pago(plan_nc()), "huella": "h"}
        n = ge._normalizar_escrito(e)
        self.assertEqual((n["otro_medio_de_pago"], n["otro_medio_de_pago_en_pagos"]), ([81], [82]))
        malos = ({"otro_medio_de_pago": [81, 83], "otro_medio_de_pago_en_pagos": [82, 84]}, {"otro_medio_de_pago_en_pagos": []},
                 {"otro_medio_de_pago": [], "otro_medio_de_pago_en_pagos": []}, {"asientos_contables_movimientos": [7001, 7002, 7003]},
                 {"asientos_contables_movimientos": [7001]}, {"otro_medio_de_pago": ["x"]})
        for cambio in malos:
            with self.subTest(cambio=cambio), self.assertRaises(ge.ErrorDeshacer) as cm:
                ge._normalizar_escrito({**e, **cambio})
            self.assertEqual(cm.exception.codigo, "escrito_invalido")
        # el registro de un pago de la v1.11 (sin las claves nuevas) sigue siendo válido
        viejo = {k: v for k, v in {**escrito_pago(plan_de()), "huella": "h"}.items() if not k.startswith("otro_medio")}
        self.assertEqual(ge._normalizar_escrito(viejo)["otro_medio_de_pago"], [])

    class CursorHuella:
        """Devuelve, por tabla, una fila inventada y estable; anota las tablas consultadas."""
        def __init__(self):
            self.tablas = []

        def execute(self, sql, params=None):
            self.t = re.search(r'FROM public\."(\w+)"', sql).group(1)
            self.tablas.append(self.t)

        def fetchall(self):
            return [tuple(datetime(2026, 11, 30, 16, 5, 9) if "fec" in c or c == "fecha" else 121000.5 if c.startswith("imp")
                          else f"t{self.t[:3]}" if c.startswith(("des", "obs", "nro_mov")) else 7 for c in gp.COLUMNAS[self.t])]

    def test_la_huella_de_un_pago_de_la_v1_11_queda_identica(self):
        # Valor calculado con el código de la v1.11.2 (antes de sumar las tablas de otro medio) sobre las mismas filas.
        e = {t: [i + 1] for i, t in enumerate(gp.TABLAS_ESCRITO)}
        e["otro_medio_de_pago"], e["otro_medio_de_pago_en_pagos"] = [], []
        cur = self.CursorHuella()
        self.assertEqual(ge.huella(cur, e, gp.TABLAS_ESCRITO), "501208d804240eb0b4a2720aa76396faa464e8972cee730a3b62a4c40dd11eb5")
        self.assertNotIn("otro_medio_de_pago", cur.tablas)
        e.pop("otro_medio_de_pago"), e.pop("otro_medio_de_pago_en_pagos")      # un registro viejo ni trae las claves
        self.assertEqual(ge.huella(self.CursorHuella(), e, gp.TABLAS_ESCRITO), "501208d804240eb0b4a2720aa76396faa464e8972cee730a3b62a4c40dd11eb5")

    def test_con_ids_de_otro_medio_la_huella_los_incluye_y_cambia(self):
        e = {t: [i + 1] for i, t in enumerate(gp.TABLAS_ESCRITO)}
        cur = self.CursorHuella()
        con = ge.huella(cur, e, gp.TABLAS_ESCRITO)
        self.assertIn("otro_medio_de_pago", cur.tablas)
        self.assertIn("otro_medio_de_pago_en_pagos", cur.tablas)
        self.assertNotEqual(con, "501208d804240eb0b4a2720aa76396faa464e8972cee730a3b62a4c40dd11eb5")

    # ---- flujo
    def test_el_flujo_carga_la_nota_y_devuelve_la_descripcion_en_el_plan(self):
        r, con, m = _FlujoNC.correr_nc(self, False)
        self.assertEqual((r["estado"], r["clase"]), ("cargada", "pago"))
        self.assertEqual(r["plan"]["medios"], [{"medio": "otro", "importe": 121000.0, "descripcion": "NC 9-990"}])
        con.commit.assert_called_once()

    def test_el_flujo_rechaza_el_repetido_la_nc_pendiente_y_la_ya_cargada_sin_escribir(self):
        casos = ((dict(otros_medios_recientes=[otro_medio(descripcion="NC 9-990")]), "posible_duplicado"),
                 (dict(nc_pendientes=[{"id": 1, "tipo": 2, "suc": 1, "nro": 1, "saldo": 10.0}]), "nc_comprobante_pendiente"),
                 (dict(nc_cargada={"id": 1, "tipo": 2, "suc": 9, "nro": 990}), "nc_ya_cargada_como_comprobante"))
        for ref, codigo in casos:
            with self.subTest(codigo=codigo):
                r, con, m = _FlujoNC.correr_nc(self, False, ref=ref_base(**ref))
                self.assertEqual((r["estado"], r["codigo"]), ("rechazada", codigo))
                self.assertIn("detalle", r)
                m["escribir"].assert_not_called()
                con.commit.assert_not_called()

    def test_confirmar_duplicado_en_el_flujo_carga(self):
        r, con, m = _FlujoNC.correr_nc(self, False, p=nc(confirmar_duplicado=True),
                                       ref=ref_base(otros_medios_recientes=[otro_medio(descripcion="NC 9-990")]))
        self.assertEqual((r["estado"], r["duplicado_de"]["motivo"]), ("cargada", "numero"))

    # ---- deshacer
    def test_deshacer_borra_el_vinculo_antes_que_el_medio(self):
        plan = plan_nc()
        preparar = DeshacerPago.preparar
        t = DeshacerPago("test_sin_confirmar_solo_informa")
        t.setUp()
        self.addCleanup(lambda: (t.doCleanups(), t.tearDown()))
        con, cur, _ = preparar(t, plan=plan)
        r = t.deshacer(True)
        self.assertEqual((r["estado"], r["pago_id"]), ("deshecha", 900))
        self.assertEqual(cur.borrados, ["asientos_contables_movimientos", "asientos_contables", "otro_medio_de_pago_en_pagos",
                                        "otro_medio_de_pago", "pagos"])
        self.assertEqual(r["borrado"]["otro_medio_de_pago"], 1)

    def test_deshacer_se_niega_si_el_otro_medio_se_uso_en_un_recibo_o_si_cuelga_otro(self):
        plan = plan_nc()
        for extra in ({"colgadas": ["otro_medio_de_pago_en_recibos.fk_id_otro_medio_de_pago"]},
                      {"FROM otro_medio_de_pago_en_pagos WHERE fk_id_pago": [(82, 81), (99, 98)]}):
            t = DeshacerPago("test_sin_confirmar_solo_informa")
            t.setUp()
            self.addCleanup(lambda t=t: (t.doCleanups(), t.tearDown()))
            kw = extra if "colgadas" in extra else {"cambios": extra}
            con, cur, _ = DeshacerPago.preparar(t, plan=plan, **(kw if "colgadas" in kw else extra))
            r = t.deshacer(True)
            self.assertEqual(r["estado"], "rechazada")
            self.assertEqual(cur.borrados, [])
            con.commit.assert_not_called()

    def test_las_filas_colgadas_buscan_por_la_columna_del_otro_medio_y_no_cuentan_las_propias(self):
        plan = plan_nc()
        cur = tge.CursorGuion([("FROM pg_constraint", []),
                               ("information_schema.columns AS c", [("otro_medio_de_pago_en_recibos", "fk_id_otro_medio_de_pago"),
                                                                    ("otro_medio_de_pago_en_pagos", "fk_id_otro_medio_de_pago")]),
                               ("SELECT count(*) FROM public", [(1,)])])
        res = ge._filas_colgadas_pago(cur, escrito_pago(plan))
        self.assertEqual(res, ["otro_medio_de_pago_en_pagos.fk_id_otro_medio_de_pago", "otro_medio_de_pago_en_recibos.fk_id_otro_medio_de_pago"])
        propia = next(c for c in cur.consultas if '"otro_medio_de_pago_en_pagos"' in c[0] and "SELECT count" in c[0])
        self.assertIn("id_otro_medio_de_pago_en_pago <> ALL(%s)", propia[0])
        self.assertEqual(propia[1], [[81], [82]])

    # ---- retomada
    def test_la_retomada_encuentra_la_nota_ya_cargada_y_la_huella_se_compara_con_las_dos_tablas(self):
        t = RetomadaDePago("test_nada_encontrado_es_conclusivo")
        t.setUp()
        self.addCleanup(lambda: (t.doCleanups(), t.tearDown()))
        plan = plan_nc()
        e = {**escrito_pago(plan), "huella": "h"}
        ge.diario_escribir("cargada", {"id": 8, "clave": "p"}, "b", escrito=e)
        carga = t.carga(payload={"propuesta": nc(), "total_pesos": 121000.0})
        vistas = []
        with mock.patch.object(ge, "huella", side_effect=lambda cur, esc, tablas: vistas.append((esc, tablas)) or "h"):
            (res, cur) = t.buscar(carga=carga, **{"FROM pagos AS p WHERE": [(900, 102101)], "FROM pagos_en_comprobantes_compras": []})
        self.assertEqual(res[:2], (900, True))
        self.assertNotIn("problema", res[2])
        self.assertEqual((res[2]["imputaciones"], res[2]["a_favor"]), ([], 121000.0))
        self.assertEqual(vistas[0][1], gp.TABLAS_ESCRITO)
        self.assertEqual(vistas[0][0]["otro_medio_de_pago"], [81])

    # ---- referencias
    def test_buscar_en_la_retomada_cuenta_el_otro_medio_en_el_total_del_pago(self):
        self.assertIn("otro_medio_de_pago_en_pagos", ge._MEDIOS_DE_PAGO)


class _FlujoNC(_Flujo):
    def correr_nc(test, en_seco, p=None, ref=None):
        flujo = _FlujoNC("correr")
        flujo.setUp()
        test.addCleanup(lambda: (flujo.doCleanups(), flujo.tearDown()))
        return flujo.correr(en_seco, carga=flujo.carga(p or nc()), ref=ref or ref_base())

    def runTest(self):
        pass


class ReferenciasDeUnPagoConOtroMedio(tge.Base):
    """Las lecturas que el planificador necesita para «otro medio»."""

    def leer(self, p, cur=None, dep=None):
        cur = cur or self.cursor()
        return ge.leer_referencias_pago(cur, p, AHORA, {}, {"asientos_contables.des_asiento_contable": 90}, dep), cur

    def cursor(self, **filas):
        guion = {
            "FROM proveedores WHERE id_proveedor": [(500, "Proveedor de Prueba S.A.", True)],
            "FROM operarios": [(77,)], "FROM cajas": [(1, True)], "FROM cuentas_bancarias": [(11, True, 109)],
            "SELECT fk_id_plan_de_cuenta_otro": [(198,)],
            "FROM information_schema.columns WHERE table_schema = 'public'": [(1,)],
            "FROM planes_de_cuentas_config": [(89, 4)],
            "max(nro_pago)": [(102101,)], "max(nro_grupo_asiento_contable)": [(301,)],
            "JOIN otro_medio_de_pago_en_pagos AS op": [],
            "FROM pg_class c": [(1,)],
            "NOT EXISTS (SELECT 1 FROM notas_creditos_compras_en_pagos": [],
            "FROM comprobantes_compras WHERE fk_id_proveedor": [],
            "c.estado_comprobante_compra = 'activo'": [],
            "FROM pagos AS p WHERE p.fk_id_proveedor": [],
        }
        guion.update(filas)
        return tge.CursorGuion(list(guion.items()))

    def test_la_cuenta_del_haber_de_otro_sale_de_su_columna(self):
        ref, cur = self.leer(nc())
        self.assertEqual(ref.cuenta_otro, 198)
        sql, _ = next(c for c in cur.consultas if "information_schema.columns" in c[0])
        self.assertIn("column_name = 'fk_id_plan_de_cuenta_efectivo'", sql)    # la primera sigue siendo la de efectivo
        self.assertTrue(any("column_name = 'fk_id_plan_de_cuenta_otro'" in c[0] for c in cur.consultas))
        ref, _ = self.leer(nc(), cur=self.cursor(**{"SELECT fk_id_plan_de_cuenta_otro": [(198,), (199,)]}))
        self.assertIsNone(ref.cuenta_otro)
        ref, cur = self.leer(propuesta(), cur=self.cursor(**{"FROM information_schema.columns WHERE table_schema = 'public'": []}))
        self.assertIsNone(ref.cuenta_otro)
        self.assertFalse(any("fk_id_plan_de_cuenta_otro FROM" in c[0] for c in cur.consultas))

    def test_lee_los_otros_medios_del_proveedor_de_180_dias_atras_a_30_adelante(self):
        fila = (1700, 102050, datetime(2026, 11, 20, 9, 0), "NC 9-990", 5000.0, datetime(2026, 11, 25, 9, 0))
        ref, cur = self.leer(nc(), cur=self.cursor(**{"JOIN otro_medio_de_pago_en_pagos AS op": [fila, (1701, 5, datetime(2026, 11, 21), None, None, None)]}))
        self.assertEqual(ref.otros_medios_recientes, [
            {"id": 1700, "nro": 102050, "fecha": datetime(2026, 11, 20, 9, 0), "descripcion": "NC 9-990", "importe": 5000.0,
             "carga": datetime(2026, 11, 25, 9, 0)},
            {"id": 1701, "nro": 5, "fecha": datetime(2026, 11, 21), "descripcion": None, "importe": None, "carga": None}])
        sql, params = next(c for c in cur.consultas if "JOIN otro_medio_de_pago_en_pagos AS op" in c[0])
        # 180 días antes de la fecha del pago, 60 después, y lo cargado en los últimos 60 días respecto de hoy
        self.assertEqual(params, (500, date(2026, 6, 3), date(2027, 1, 29), datetime(2026, 10, 1, 16, 5, 9, 654321)))
        self.assertIn("p.fec_carga_pago >= %s", sql)

    def test_sin_otro_medio_no_lee_nada_de_notas_ni_de_otros_medios(self):
        _, cur = self.leer(propuesta())
        for texto in ("JOIN otro_medio_de_pago_en_pagos", "notas_creditos_compras_en_pagos", "FROM comprobantes_compras WHERE"):
            self.assertFalse(any(texto in c[0] for c in cur.consultas), texto)

    def test_nc_comprobante_con_saldo_sin_aplicar_mide_total_menos_imputado_y_excluye_las_aplicadas(self):
        filas = [(77, datetime(2026, 1, 5), 2, 9, 12, 500000, 100000), (78, datetime(2026, 1, 6), 4, 9, 13, 100000, 100000)]
        ref, cur = self.leer(nc(), cur=self.cursor(**{"NOT EXISTS (SELECT 1 FROM notas_creditos_compras_en_pagos": filas}))
        self.assertEqual([(c["id"], c["saldo"]) for c in ref.nc_pendientes], [(77, 4000.0), (78, 0.0)])
        sql, params = next(c for c in cur.consultas if "NOT EXISTS" in c[0])
        self.assertEqual(params, (500, [2, 4, 14], datetime(2026, 10, 1, 16, 5, 9, 654321)))    # solo las de los últimos 60 días
        self.assertIn("c.fec_comprobante_compra >= %s", sql)
        for texto in ("genera_cta_cte IS TRUE", "estado_comprobante_compra = 'activo'", "pagos_en_comprobantes_compras",
                      "notas_creditos_compras_en_pagos AS n WHERE n.fk_id_comprobante_compra = c.id_comprobante_compra"):
            self.assertIn(texto, sql)
        # y el planificador, con esas lecturas, frena por la 77 y no por la 78
        e = rechaza_con(self, nc(), ref)
        self.assertEqual([c["id"] for c in e.detalle["comprobantes"]], [77])

    def test_una_tabla_de_notas_ausente_es_un_error_de_estructura(self):
        with self.assertRaises(ge.ErrorEstructura):
            self.leer(nc(), cur=self.cursor(**{"FROM pg_class c": []}))

    def test_la_nc_de_la_referencia_ya_cargada_como_comprobante(self):
        ref, cur = self.leer(nc(), cur=self.cursor(**{"FROM comprobantes_compras WHERE fk_id_proveedor": [(88, 2, 9, 990)]}))
        self.assertEqual(ref.nc_cargada, {"id": 88, "tipo": 2, "suc": 9, "nro": 990})
        sql, params = next(c for c in cur.consultas if "FROM comprobantes_compras WHERE fk_id_proveedor" in c[0])
        self.assertEqual(params, (500, [2, 4, 14], 9, 990))      # los tres tipos de NC, activa o no (una anulada también frena)
        e = rechaza_con(self, nc(), ref)
        self.assertEqual(e.codigo, "nc_ya_cargada_como_comprobante")

    def test_sin_referencia_o_de_recibo_no_busca_la_nc_como_comprobante(self):
        for p in (nc(referencia=None), nc(referencia={"tipo": "recibo", "punto_venta": 9, "numero": 990}), nc(referencia={"tipo": "x"})):
            _, cur = self.leer(p)
            self.assertFalse(any("FROM comprobantes_compras WHERE fk_id_proveedor" in c[0] for c in cur.consultas))

    def test_sin_proveedor_no_busca_nada(self):
        _, cur = self.leer(nc(), cur=self.cursor(**{"FROM proveedores WHERE id_proveedor": []}))
        self.assertFalse(any("notas_creditos" in c[0] or "JOIN otro_medio" in c[0] for c in cur.consultas))


def rechaza_con(test, p, ref):
    with test.assertRaises(gc.NoCargable) as cm:
        gp.planificar(p, ref, AHORA)
    return cm.exception


class EstructuraDeOtroMedio(tge.Base):
    """Las tablas de otro medio solo se exigen cuando el pago las usa."""
    filas = EstructuraDePagos.filas
    cursor = EstructuraDePagos.cursor

    def test_sin_las_tablas_de_otro_medio_pasa_la_receta_base_y_falla_la_completa(self):
        sin = [f for f in self.filas(gp.COLUMNAS, gp.TIPOS) if f[0] not in gp.TABLAS_OTRO]
        ge.verificar_estructura(self.cursor(sin), gp.COLUMNAS_BASE, gp.TIPOS_BASE)
        with self.assertRaises(ge.ErrorEstructura) as cm:
            ge.verificar_estructura(self.cursor(sin), gp.COLUMNAS, gp.TIPOS)
        self.assertIn("otro_medio_de_pago: la tabla no existe", str(cm.exception))
        self.assertEqual(gp.estructura_de(False), (gp.COLUMNAS_BASE, gp.TIPOS_BASE))
        self.assertEqual(gp.estructura_de(True), (gp.COLUMNAS, gp.TIPOS))
        self.assertTrue(set(gp.TABLAS_OTRO).isdisjoint(gp.COLUMNAS_BASE))

    def test_un_desfase_de_las_tablas_de_otro_medio_no_toca_la_base(self):
        todas = [f for f in self.filas(gp.COLUMNAS, gp.TIPOS) if f[1] != "fk_id_caja" or f[0] != "otro_medio_de_pago_en_pagos"]
        ge.verificar_estructura(self.cursor([f for f in todas if f[0] in gp.COLUMNAS_BASE]), gp.COLUMNAS_BASE, gp.TIPOS_BASE)
        with self.assertRaises(ge.ErrorEstructura):
            ge.verificar_estructura(self.cursor([f for f in todas if f[0] in gp.COLUMNAS_OTRO]), gp.COLUMNAS_OTRO, gp.TIPOS_OTRO)

    def test_la_descripcion_acepta_varchar_o_text_y_rechaza_otro_tipo(self):
        filas = self.filas(gp.COLUMNAS, gp.TIPOS)
        for tipo, ok in (("character varying", True), ("text", True), ("integer", False)):
            cambiadas = [(t, c, l, tipo if c == "des_otro_medio_de_pago" else d) for t, c, l, d in filas]
            with self.subTest(tipo=tipo):
                if ok:
                    ge.verificar_estructura(self.cursor(cambiadas), gp.COLUMNAS, gp.TIPOS)
                else:
                    with self.assertRaises(ge.ErrorEstructura) as cm:
                        ge.verificar_estructura(self.cursor(cambiadas), gp.COLUMNAS, gp.TIPOS)
                    self.assertIn("des_otro_medio_de_pago: es integer y se esperaba character varying o text", str(cm.exception))

    def test_comprobar_estructura_informa_el_desfase_de_otro_medio_sin_frenar(self):
        def estructura(cur, columnas=None, tipos=None):
            if columnas is gp.COLUMNAS_OTRO:
                raise ge.ErrorEstructura("cambió otro medio")
            return {}
        with mock.patch.object(ge, "conectar_garro", return_value=mock.MagicMock()), \
                mock.patch.object(ge, "verificar_estructura", side_effect=estructura), \
                mock.patch.object(ge, "leer_referencias", return_value=tge.ref_base()), \
                mock.patch.object(ge, "leer_referencias_movimiento", return_value=tge.ref_mov()), \
                mock.patch.object(ge, "leer_referencias_pago", return_value=ref_base()):
            r = ge.comprobar_estructura({})
        self.assertEqual((r["estructura"], r["ordenes_de_pago"]["estructura_otro_medio"]), ("OK", False))


class EstructuraSegunElMedio(_Flujo):
    def test_un_pago_con_otro_medio_exige_las_tablas_nuevas_y_uno_sin_otro_no(self):
        _, _, m = self.correr(True, carga=self.carga(nc()))
        self.assertEqual(m["estructura"].call_args.args[1:], (gp.COLUMNAS, gp.TIPOS))
        _, _, m = self.correr(True, carga=self.carga(mixto()))
        self.assertEqual(m["estructura"].call_args.args[1:], (gp.COLUMNAS_BASE, gp.TIPOS_BASE))

    def test_la_estructura_de_otro_medio_rota_frena_la_nota_y_no_el_efectivo(self):
        def estructura(cur, columnas=None, tipos=None):
            if columnas is gp.COLUMNAS:
                raise ge.ErrorEstructura("cambió otro medio")
            return {}
        r, _, m = self.correr(False, carga=self.carga(nc()), extra=[mock.patch.object(ge, "verificar_estructura", side_effect=estructura)])
        self.assertEqual((r["estado"], r["codigo"]), ("error", "estructura"))
        m["escribir"].assert_not_called()
        r, _, _ = self.correr(False, extra=[mock.patch.object(ge, "verificar_estructura", side_effect=estructura)])
        self.assertEqual(r["estado"], "cargada")

    def test_lleva_otro(self):
        self.assertTrue(ge.lleva_otro(nc()))
        for p in (propuesta(), mixto(), {}, None, {"medios": "otro"}, {"medios": ["otro"]}):
            self.assertFalse(ge.lleva_otro(p))


class DeshacerSegunElMedio(tge.Base):
    CFG, COPIA = DeshacerPago.CFG, DeshacerPago.COPIA
    preparar = DeshacerPago.preparar
    deshacer = DeshacerPago.deshacer

    def test_deshacer_un_pago_de_la_v1_11_no_exige_ni_lee_las_tablas_de_otro_medio(self):
        _, cur, mocks = self.preparar()
        r = self.deshacer(False)
        self.assertEqual(r["estado"], "sin_confirmar")
        self.assertEqual(mocks[1].call_args.args[1:], (gp.COLUMNAS_BASE, gp.TIPOS_BASE))
        self.assertFalse(any("id_otro_medio_de_pago_en_pago, fk_id_otro_medio_de_pago" in c[0] for c in cur.consultas))

    def test_deshacer_una_nota_exige_las_tablas_nuevas(self):
        _, _, mocks = self.preparar(plan=plan_nc())
        r = self.deshacer(False)
        self.assertEqual(r["estado"], "sin_confirmar")
        self.assertEqual(mocks[1].call_args.args[1:], (gp.COLUMNAS, gp.TIPOS))


def test_la_referencia_es_publica():
    assert gp.referencia_de(nc()) == ("nota_credito", 9, 990)
    assert gp.referencia_de(propuesta()) is None


if __name__ == "__main__":
    unittest.main()
