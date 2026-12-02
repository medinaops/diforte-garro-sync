"""Tests del planificador de órdenes de pago (garro_pagos.py): unittest de la stdlib, sin base ni red.

Correr desde esta carpeta:  python -m pytest -q   (o:  python -m unittest -v test_garro_pagos)
Todos los datos son inventados.
"""

import json
import unittest
from datetime import date, datetime, timedelta

import garro_cargas as gc
import garro_pagos as gp

AHORA = datetime(2026, 11, 30, 16, 5, 9, 654321)
RAZON = "Proveedor de Prueba S.A."


def ref_base(**cambios) -> gp.Referencias:
    datos = dict(
        proveedor={"id": 500, "razon_social": RAZON, "activo": True}, operario_id=77, caja={"id": 1, "habilitada": True},
        cuenta_bancaria={"id": 11, "activa": True, "plan": 109}, cuenta_proveedores=89, cuenta_efectivo=4, cuenta_otro=198,
        siguiente_nro_pago=102101, siguiente_grupo=301,
        objetivo={"id": 9001, "tipo": 1, "suc": 4, "nro": 123, "total": 121000.0, "saldo": 121000.0},
        candidatos=[], pagos_parecidos=[], largos={})
    datos.update(cambios)
    return gp.Referencias(**datos)


def comprobante(**cambios) -> dict:
    return {"modo": "comprobante", "comprobante_id": 9001, **cambios}


def propuesta(**cambios) -> dict:
    p = {"clase": "pago", "proveedor_garro": {"id": 500}, "importe": 121000.0, "fecha": "2026-11-30", "caja": 1,
         "medios": [{"medio": "efectivo", "importe": 121000.0}], "imputacion": comprobante(),
         "confirmar_duplicado": False, "requiere_revision": False}
    p.update(cambios)
    return p


def mixto(**cambios) -> dict:
    return propuesta(medios=[{"medio": "transferencia", "importe": 100000.5, "cuenta_bancaria_id": 11},
                             {"medio": "efectivo", "importe": 20999.5}], **cambios)


def automatica(**cambios) -> dict:
    return propuesta(imputacion={"modo": "automatica"}, **cambios)


def cand(id, dia, saldo, tipo=1, suc=1, nro=1) -> dict:
    return {"id": id, "fecha": f"2026-11-{dia:02d}T10:00:00", "tipo": tipo, "suc": suc, "nro": nro, "saldo": saldo}


def rechaza(test, p, codigo, ref=None, **kw):
    with test.assertRaises(gc.NoCargable) as cm:
        gp.planificar(p, ref or ref_base(), AHORA, **kw)
    test.assertEqual(cm.exception.codigo, codigo, cm.exception.mensaje)
    return cm.exception


class Filas(unittest.TestCase):
    def test_efectivo_reproduce_las_filas_del_programa(self):
        plan = gp.planificar(propuesta(), ref_base(), AHORA)
        momento = datetime(2026, 11, 30, 16, 5, 9)
        self.assertEqual(plan.pago, {
            "fec_pago": momento, "nro_pago": 102101, "obs_pago": "", "nro_suc_pago": 1, "fec_carga_pago": momento,
            "fk_id_operario": 77, "fk_id_proveedor": 500, "fk_id_tipo_pago": 1})
        (m,) = plan.medios
        self.assertEqual((m["medio"], m["tabla"], m["tabla_vinculo"]),
                         ("efectivo", "efectivo_medio_de_pago", "efectivo_medio_de_pago_en_pagos"))
        self.assertEqual(m["fila"], {"imp_efectivo_medio_de_pago": 121000.0, "imp_equivalente_peso": 1, "fk_id_moneda": 1,
                                     "fecha": momento, "fk_id_caja": 1, "es_ctacte": True})
        self.assertEqual(m["vinculo"], {"fk_id_caja": 1})
        f = plan.asiento["fila"]
        self.assertEqual(f["des_asiento_contable"], "ORDEN DE PAGO 0001-00102101 PROVEEDOR DE PRUEBA S.A.")
        self.assertEqual((f["fec_asiento_contable"], f["nro_grupo_asiento_contable"], f["fk_id_operario"]), (momento, 301, 77))
        self.assertEqual((f["modulo"], f["visado"], f["manual"], f["es_ctacte"], f["nro_orden_manual_asiento_contable"]),
                         (None, False, False, True, None))
        self.assertEqual([(x["es_debe"], x["fk_id_plan_de_cuenta"], x["imp_asiento_contable_movimiento"], x["obs_asiento_contable_movimiento"])
                          for x in plan.asiento["movimientos"]], [(True, 89, 121000.0, ""), (False, 4, 121000.0, "")])

    def test_transferencia_usa_la_cuenta_contable_del_banco(self):
        p = propuesta(medios=[{"medio": "transferencia", "importe": 121000.0, "cuenta_bancaria_id": 11}])
        plan = gp.planificar(p, ref_base(), AHORA)
        (m,) = plan.medios
        self.assertEqual(m["fila"], {
            "nro_movimiento_cuenta_bancaria": "", "imp_movimiento_cuenta_bancaria": 121000.0, "obs_movimiento_cuenta_bancaria": "",
            "fec_movimiento_cuenta_bancaria": datetime(2026, 11, 30, 16, 5, 9), "fk_id_cuenta_bancaria": 11,
            "fk_id_plan_de_cuenta": 109, "fec_visado_movimiento_cuenta_bancaria": None,
            "tipo_movimiento_cuenta_bancaria": "TRANSFERENCIA BANCARIA"})
        self.assertEqual((m["tabla"], m["tabla_vinculo"], m["vinculo"]),
                         ("movimientos_cuentas_bancarias", "movimientos_cuenta_bancaria_en_pagos", {"fk_id_caja": 1}))
        self.assertEqual(plan.asiento["movimientos"][1]["fk_id_plan_de_cuenta"], 109)

    def test_mixto_pone_el_haber_de_efectivo_antes_que_el_del_banco_aunque_venga_al_reves(self):
        plan = gp.planificar(mixto(), ref_base(), AHORA)
        self.assertEqual([m["medio"] for m in plan.medios], ["efectivo", "transferencia"])
        mov = plan.asiento["movimientos"]
        self.assertEqual([(x["es_debe"], x["fk_id_plan_de_cuenta"], x["imp_asiento_contable_movimiento"]) for x in mov],
                         [(True, 89, 121000.0), (False, 4, 20999.5), (False, 109, 100000.5)])
        self.assertEqual(sum(round(x["imp_asiento_contable_movimiento"] * 100) for x in mov[1:]), round(mov[0]["imp_asiento_contable_movimiento"] * 100))

    def test_las_claves_de_cada_fila_son_las_columnas_menos_las_claves_que_pone_el_escritor(self):
        plan = gp.planificar(mixto(), ref_base(), AHORA)
        self.assertEqual(set(plan.pago) | {"id_pago"}, set(gp.COLUMNAS["pagos"]))
        for m in plan.medios:
            pk = "id_efectivo_medio_de_pago" if m["medio"] == "efectivo" else "id_movimiento_cuenta_bancaria"
            self.assertEqual(set(m["fila"]) | {pk}, set(gp.COLUMNAS[m["tabla"]]))
            self.assertEqual(set(m["vinculo"]) | {"fk_id_pago", "fk_id_caja"} | {c for c in gp.COLUMNAS[m["tabla_vinculo"]] if c.startswith(("id_", "fk_id_efectivo", "fk_id_movimiento"))},
                             set(gp.COLUMNAS[m["tabla_vinculo"]]))
        self.assertEqual(set(plan.asiento["fila"]) | {"id_asiento_contable", "fk_id_pago"}, set(gp.COLUMNAS["asientos_contables"]))
        for x in plan.asiento["movimientos"]:
            self.assertEqual(set(x) | {"id_asiento_contable_movimiento", "fk_id_asiento_contable"}, set(gp.COLUMNAS["asientos_contables_movimientos"]))
        for i in plan.imputaciones:
            self.assertEqual(set(i) | {"id_pago_en_comprobante_compra", "fk_id_pago"}, set(gp.COLUMNAS["pagos_en_comprobantes_compras"]))
        for tabla, cols in gp.COLUMNAS.items():
            self.assertEqual(set(gp.TIPOS[tabla]), set(cols), tabla)
        self.assertEqual(set(gp.TABLAS_ESCRITO), set(gp.COLUMNAS))

    def test_fecha_pedida_con_la_hora_de_la_carga_sin_microsegundos(self):
        plan = gp.planificar(propuesta(fecha="2026-11-27"), ref_base(), AHORA)
        self.assertEqual(plan.pago["fec_pago"], datetime(2026, 11, 27, 16, 5, 9))
        self.assertEqual(plan.pago["fec_carga_pago"], datetime(2026, 11, 30, 16, 5, 9))
        self.assertGreaterEqual(plan.pago["fec_carga_pago"], plan.pago["fec_pago"])
        self.assertEqual(plan.medios[0]["fila"]["fecha"], plan.pago["fec_pago"])
        self.assertEqual(plan.asiento["fila"]["fec_asiento_contable"], plan.pago["fec_pago"])

    def test_la_descripcion_del_asiento_se_recorta_al_largo_de_la_columna_y_conserva_los_espacios(self):
        ref = ref_base(proveedor={"id": 500, "razon_social": "Ñandú  y   Cía S.R.L.", "activo": True},
                       largos={"asientos_contables.des_asiento_contable": 40})
        d = gp.planificar(propuesta(), ref, AHORA).asiento["fila"]["des_asiento_contable"]
        self.assertEqual(d, "ORDEN DE PAGO 0001-00102101 ÑANDÚ  Y   CÍA"[:40])
        self.assertEqual(len(d), 40)
        completo = gp.planificar(propuesta(), ref_base(proveedor={"id": 500, "razon_social": "Ñandú  y   Cía S.R.L.", "activo": True}), AHORA)
        self.assertEqual(completo.asiento["fila"]["des_asiento_contable"], "ORDEN DE PAGO 0001-00102101 ÑANDÚ  Y   CÍA S.R.L.")

    def test_el_numero_sale_de_la_referencia(self):
        plan = gp.planificar(propuesta(), ref_base(siguiente_nro_pago=5), AHORA)
        self.assertEqual(plan.pago["nro_pago"], 5)
        self.assertIn("0001-00000005", plan.asiento["fila"]["des_asiento_contable"])
        self.assertEqual(plan.resumen()["nro_pago"], "0001-00000005")

    def test_el_resumen_es_serializable(self):
        r = gp.planificar(propuesta(), ref_base(), AHORA).resumen()
        self.assertEqual(json.loads(json.dumps(r)), r)


class Validaciones(unittest.TestCase):
    def test_propuesta_ausente_o_marcada_para_revisar(self):
        rechaza(self, None, "sin_propuesta")
        rechaza(self, propuesta(requiere_revision=True), "requiere_revision")
        p = propuesta(); del p["requiere_revision"]
        rechaza(self, p, "requiere_revision")

    def test_importe(self):
        for malo in (0, -5, 10.005, float("nan"), float("inf"), "100", True, None, 1e10):
            with self.subTest(importe=malo):
                rechaza(self, propuesta(importe=malo), "importe")
        rechaza(self, propuesta(medios=[{"medio": "efectivo", "importe": 0}]), "importe")
        rechaza(self, propuesta(medios=[{"medio": "efectivo", "importe": 120999.99}]), "importe")
        rechaza(self, propuesta(), "importe", total_pesos=121000.5)
        rechaza(self, propuesta(), "importe", total_pesos="121000")
        gp.planificar(propuesta(), ref_base(), AHORA, total_pesos=121000.0)

    def test_medios(self):
        rechaza(self, propuesta(medios=[]), "medios")
        rechaza(self, propuesta(medios=None), "medios")
        rechaza(self, propuesta(medios=["efectivo"]), "medios")
        rechaza(self, propuesta(medios=[{"medio": "efectivo", "importe": 60500.0}] * 2), "medios")
        rechaza(self, propuesta(medios=[{"medio": "cheque", "importe": 121000.0}]), "medio_no_habilitado")
        rechaza(self, propuesta(medios=[{"medio": "efectivo", "importe": 100000.0},
                                        {"medio": "transferencia", "importe": 21000.0, "cuenta_bancaria_id": 11},
                                        {"medio": "otro", "importe": 0.01}]), "otro_solo")

    def test_caja(self):
        rechaza(self, propuesta(caja=2), "caja_invalida")
        rechaza(self, propuesta(), "caja_invalida", ref=ref_base(caja={"id": 1, "habilitada": False}))
        rechaza(self, propuesta(), "caja_invalida", ref=ref_base(caja=None))

    def test_cuenta_bancaria(self):
        t = propuesta(medios=[{"medio": "transferencia", "importe": 121000.0, "cuenta_bancaria_id": 11}])
        rechaza(self, propuesta(medios=[{"medio": "transferencia", "importe": 121000.0, "cuenta_bancaria_id": 12}]), "cuenta_invalida")
        rechaza(self, propuesta(medios=[{"medio": "transferencia", "importe": 121000.0}]), "cuenta_invalida")
        rechaza(self, t, "cuenta_invalida", ref=ref_base(cuenta_bancaria={"id": 11, "activa": False, "plan": 109}))
        rechaza(self, t, "cuenta_invalida", ref=ref_base(cuenta_bancaria=None))
        rechaza(self, propuesta(medios=[{"medio": "efectivo", "importe": 121000.0, "cuenta_bancaria_id": 11}]), "cuenta_invalida")

    def test_cuenta_contable_del_banco_no_confirmada_frena_solo_la_transferencia(self):
        ref = ref_base(cuenta_bancaria={"id": 11, "activa": True, "plan": 110})
        rechaza(self, propuesta(medios=[{"medio": "transferencia", "importe": 121000.0, "cuenta_bancaria_id": 11}]),
                "cuenta_contable_banco", ref=ref)
        rechaza(self, mixto(), "cuenta_contable_banco", ref=ref)
        rechaza(self, propuesta(medios=[{"medio": "transferencia", "importe": 121000.0, "cuenta_bancaria_id": 11}]),
                "cuenta_contable_banco", ref=ref_base(cuenta_bancaria={"id": 11, "activa": True, "plan": None}))
        gp.planificar(propuesta(), ref, AHORA)  # efectivo: la cuenta del banco no interviene

    def test_fecha(self):
        for mala in ("2026-12-01", "2026-10-30", "2026-02-30", "30/11/2026", "", None, 20261130):
            with self.subTest(fecha=mala):
                rechaza(self, propuesta(fecha=mala), "fecha")
        self.assertEqual(gp.planificar(propuesta(fecha="2026-10-31"), ref_base(), AHORA).fecha, date(2026, 10, 31))
        self.assertEqual(gp.planificar(propuesta(fecha="2026-11-30"), ref_base(), AHORA).fecha, date(2026, 11, 30))

    def test_proveedor(self):
        rechaza(self, propuesta(proveedor_garro=None), "proveedor")
        rechaza(self, propuesta(proveedor_garro={"id": 0}), "proveedor")
        rechaza(self, propuesta(), "proveedor", ref=ref_base(proveedor=None))
        rechaza(self, propuesta(), "proveedor", ref=ref_base(proveedor={"id": 500, "razon_social": RAZON, "activo": False}))
        rechaza(self, propuesta(), "proveedor", ref=ref_base(proveedor={"id": 500, "razon_social": "", "activo": True}))
        rechaza(self, propuesta(), "referencia_distinta", ref=ref_base(proveedor={"id": 501, "razon_social": RAZON, "activo": True}))

    def test_referencias_del_programa(self):
        rechaza(self, propuesta(), "sin_operario", ref=ref_base(operario_id=None))
        rechaza(self, propuesta(), "config_contable", ref=ref_base(cuenta_proveedores=90))
        rechaza(self, propuesta(), "config_contable", ref=ref_base(cuenta_efectivo=None))
        for malo in (None, 0, -1, 1.5):
            rechaza(self, propuesta(), "sin_numero", ref=ref_base(siguiente_nro_pago=malo))
        rechaza(self, propuesta(), "sin_grupo", ref=ref_base(siguiente_grupo=None))


class Imputacion(unittest.TestCase):
    def test_comprobante_completo(self):
        plan = gp.planificar(propuesta(), ref_base(), AHORA)
        self.assertEqual(plan.modo, "comprobante")
        self.assertEqual(plan.imputaciones, [{"fk_id_comprobante_compra": 9001, "imp_pago_en_comprobante_compra": 121000.0,
                                              "es_saldo_pago_anterior": False, "imp_neto_pago_en_comprobante_compra": 100000.0}])
        self.assertEqual((plan.imputado, plan.a_favor, plan.avisos), (121000.0, 0.0, []))

    def test_comprobante_con_pago_parcial_y_neto_a_dos_decimales(self):
        p = propuesta(importe=50000.55, medios=[{"medio": "efectivo", "importe": 50000.55}])
        plan = gp.planificar(p, ref_base(), AHORA)
        i = plan.imputaciones[0]
        self.assertEqual((i["imp_pago_en_comprobante_compra"], i["imp_neto_pago_en_comprobante_compra"]), (50000.55, round(50000.55 / 1.21, 2)))
        self.assertEqual(plan.a_favor, 0.0)

    def test_saldo_menor_al_pago_y_factura_ya_paga(self):
        objetivo = lambda saldo: {"id": 9001, "tipo": 1, "suc": 4, "nro": 123, "total": 121000.0, "saldo": saldo}
        rechaza(self, propuesta(), "saldo_menor_al_pago", ref=ref_base(objetivo=objetivo(120999.99)))
        rechaza(self, propuesta(), "factura_ya_paga", ref=ref_base(objetivo=objetivo(0.46)))
        rechaza(self, propuesta(), "factura_ya_paga", ref=ref_base(objetivo=objetivo(0)))
        rechaza(self, propuesta(), "factura_ya_paga", ref=ref_base(objetivo=objetivo(-3.0)))
        gp.planificar(propuesta(), ref_base(objetivo=objetivo(121000.004)), AHORA)  # el centavo de redondeo no frena

    def test_referencia_distinta_del_comprobante(self):
        rechaza(self, propuesta(imputacion=comprobante(comprobante_id=9002)), "referencia_distinta")
        rechaza(self, propuesta(imputacion={"modo": "comprobante"}), "imputacion")

    def test_el_comprobante_no_se_identifica_por_tipo_punto_de_venta_y_numero(self):
        for extra in ({"tipo": 1}, {"punto_venta": 4}, {"numero": 123}, {"tipo": 1, "punto_venta": 4, "numero": 123}):
            rechaza(self, propuesta(imputacion=comprobante(**extra)), "imputacion")                       # ni junto al id
            rechaza(self, propuesta(imputacion={"modo": "comprobante", **extra}), "imputacion")
            rechaza(self, propuesta(imputacion={"modo": "automatica", **extra}), "imputacion")

    def test_comprobante_inexistente(self):
        rechaza(self, propuesta(), "comprobante_inexistente", ref=ref_base(objetivo=None))
        rechaza(self, propuesta(), "comprobante_inexistente", ref=ref_base(objetivo={"id": 9001, "tipo": 1, "suc": 4, "nro": 123}))

    def test_modos(self):
        rechaza(self, propuesta(imputacion={"modo": "a_cuenta"}), "modo_no_habilitado")
        for malo in ({"modo": "otra"}, {}, None, "automatica"):
            with self.subTest(imputacion=malo):
                rechaza(self, propuesta(imputacion=malo), "imputacion")

    def test_el_origen_de_la_compra_identifica_el_comprobante_solo_con_dependencia(self):
        p = propuesta(imputacion={"modo": "comprobante", "origen_compra": "n8n:7"})
        plan = gp.planificar(p, ref_base(), AHORA, dependencia={"estado": "cargada"})
        self.assertEqual(plan.imputaciones[0]["fk_id_comprobante_compra"], 9001)
        rechaza(self, p, "compra_no_cargada")                            # sin dependencia: la compra nunca se encoló
        for malo in ("", None, 5, "n8n", "n8n:", "n8n:x", "n8n:7:A", "n8n:7:a:b", "otro:7", " n8n:7"):
            rechaza(self, propuesta(imputacion={"modo": "comprobante", "origen_compra": malo}), "imputacion", dependencia={"estado": "cargada"})
        rechaza(self, p, "compra_no_cargada", dependencia={"estado": "error"})
        for bueno in ("n8n:7", "n8n:12:corregida"):
            gp.planificar(propuesta(imputacion={"modo": "comprobante", "origen_compra": bueno}), ref_base(), AHORA, dependencia={"estado": "cargada"})

    def test_con_origen_de_compra_y_sin_dependencia_nunca_se_planifica_como_pago_suelto(self):
        for imputacion in ({"modo": "comprobante", "origen_compra": "n8n:7"}, {"modo": "automatica", "origen_compra": "n8n:7"},
                           {"modo": "comprobante", "comprobante_id": 9001, "origen_compra": "n8n:7"}, {"modo": "comprobante", "origen_compra": ""}):
            rechaza(self, propuesta(imputacion=imputacion), "compra_no_cargada", ref=ref_base(candidatos=[cand(1, 10, 5.0)]))
        gp.planificar(propuesta(imputacion={"modo": "automatica", "origen_compra": None}), ref_base(), AHORA)   # null = no hay origen
        rechaza(self, propuesta(imputacion={"modo": "a_cuenta", "origen_compra": "n8n:7"}), "modo_no_habilitado")

    def test_dependencia_de_una_compra(self):
        for estado in ("rechazada", "revisar", "error", "pendiente", None):
            with self.subTest(estado=estado):
                rechaza(self, propuesta(), "compra_no_cargada", dependencia={"estado": estado})
        rechaza(self, propuesta(), "compra_no_cargada", dependencia={"estado": "cargada"}, ref=ref_base(objetivo=None))
        rechaza(self, automatica(), "compra_no_cargada", dependencia={"estado": "error"})
        for estado in ("cargada", "simulada"):
            plan = gp.planificar(propuesta(), ref_base(), AHORA, dependencia={"estado": estado})
            self.assertEqual(len(plan.imputaciones), 1)


class Automatica(unittest.TestCase):
    def test_orden_dia_tipo_sucursal_numero_y_ultimo_parcial(self):
        c = [cand(3, 20, 100.0, nro=1), cand(1, 10, 100.0, nro=9), cand(2, 10, 100.0, nro=2), cand(4, 25, 100.0)]
        self.assertEqual(gp.imputar_automatica(250.0, c), [(2, 100.0), (1, 100.0), (3, 50.0)])

    def test_la_hora_del_comprobante_no_cuenta_para_el_orden(self):
        a = {**cand(1, 10, 100.0, nro=5), "fecha": "2026-11-10T18:00:00"}
        b = {**cand(2, 10, 100.0, nro=2), "fecha": "2026-11-10T08:00:00"}
        self.assertEqual(gp.imputar_automatica(100.0, [a, b]), [(2, 100.0)])

    def test_mismo_dia_ordena_por_tipo_sucursal_numero(self):
        c = [cand(1, 10, 100.0, tipo=5, suc=1, nro=1), cand(2, 10, 100.0, tipo=1, suc=9, nro=1), cand(3, 10, 100.0, tipo=1, suc=2, nro=7)]
        self.assertEqual([i for i, _ in gp.imputar_automatica(300.0, c)], [3, 2, 1])

    def test_saldos_infimos_se_saltan(self):
        c = [cand(1, 10, 0.46), cand(2, 11, 0.47), cand(3, 12, 0.0), cand(4, 13, -5.0), cand(5, 14, 50.0)]
        self.assertEqual(gp.imputar_automatica(30.0, c), [(2, 0.47), (5, 29.53)])

    def test_sobrante_imputa_todo_y_el_plan_lo_informa_a_favor(self):
        ref = ref_base(candidatos=[cand(1, 10, 40000.0), cand(2, 12, 30000.25)])
        plan = gp.planificar(automatica(), ref, AHORA)
        self.assertEqual([(i["fk_id_comprobante_compra"], i["imp_pago_en_comprobante_compra"]) for i in plan.imputaciones],
                         [(1, 40000.0), (2, 30000.25)])
        self.assertEqual(plan.imputado, 70000.25)
        self.assertEqual(plan.a_favor, 50999.75)
        self.assertTrue(any("50999.75" in a for a in plan.avisos))
        self.assertEqual(plan.resumen()["a_favor"], 50999.75)

    def test_sin_candidatos_todo_queda_a_favor_y_se_carga(self):
        plan = gp.planificar(automatica(), ref_base(candidatos=[]), AHORA)
        self.assertEqual((plan.imputaciones, plan.a_favor), ([], 121000.0))

    def test_importe_exacto_no_deja_a_favor(self):
        plan = gp.planificar(automatica(), ref_base(candidatos=[cand(1, 10, 100000.0), cand(2, 11, 21000.0), cand(3, 12, 5.0)]), AHORA)
        self.assertEqual([i["fk_id_comprobante_compra"] for i in plan.imputaciones], [1, 2])
        self.assertEqual(plan.a_favor, 0.0)
        self.assertEqual(plan.avisos, [])

    def test_aritmetica_en_centavos_sin_error_de_float(self):
        c = [cand(1, 10, 0.1 + 0.2 + 100.0), cand(2, 11, 100.0)]
        (a, i1), (b, i2) = gp.imputar_automatica(200.3, c)
        self.assertEqual((a, b, i1, i2), (1, 2, 100.3, 100.0))

    def test_imp_neto_de_las_imputaciones_automaticas(self):
        plan = gp.planificar(automatica(), ref_base(candidatos=[cand(1, 10, 121000.0)]), AHORA)
        self.assertEqual(plan.imputaciones[0]["imp_neto_pago_en_comprobante_compra"], 100000.0)

    def test_orden_dudoso_si_el_parcial_cae_en_un_dia_con_tipos_o_sucursales_distintos(self):
        c = [cand(1, 10, 100.0, tipo=1, suc=1, nro=1), cand(2, 10, 100.0, tipo=5, suc=1, nro=1), cand(3, 11, 100.0)]
        with self.assertRaises(gc.NoCargable) as cm:
            gp.imputar_automatica(150.0, c)
        self.assertEqual(cm.exception.codigo, "orden_dudoso")
        c2 = [cand(1, 10, 100.0, tipo=1, suc=1, nro=1), cand(2, 10, 100.0, tipo=1, suc=2, nro=1)]
        with self.assertRaises(gc.NoCargable):
            gp.imputar_automatica(100.0, c2)  # cierra uno solo de dos: cuál depende del desempate
        rechaza(self, automatica(importe=150.0, medios=[{"medio": "efectivo", "importe": 150.0}]), "orden_dudoso",
                ref=ref_base(candidatos=c))

    def test_no_es_dudoso_si_el_dia_se_cierra_entero_o_es_del_mismo_tipo_y_sucursal(self):
        mismo_dia = [cand(1, 10, 100.0, tipo=1), cand(2, 10, 100.0, tipo=5)]
        self.assertEqual(len(gp.imputar_automatica(200.0, mismo_dia)), 2)                      # cierra el día completo
        self.assertEqual(len(gp.imputar_automatica(500.0, mismo_dia + [cand(3, 11, 100.0)])), 3)  # sobra: nada queda afuera
        misma_serie = [cand(1, 10, 100.0, nro=1), cand(2, 10, 100.0, nro=2)]
        self.assertEqual(gp.imputar_automatica(150.0, misma_serie), [(1, 100.0), (2, 50.0)])  # el número manda
        # el empate está en un día anterior al del parcial: ya se cerró entero
        previo = [cand(1, 10, 100.0, tipo=1), cand(2, 10, 100.0, tipo=5), cand(3, 11, 100.0)]
        self.assertEqual(gp.imputar_automatica(250.0, previo), [(1, 100.0), (2, 100.0), (3, 50.0)])

    def test_un_saldo_infimo_no_cuenta_para_el_desempate(self):
        c = [cand(1, 10, 100.0, tipo=1), cand(2, 10, 0.3, tipo=5)]
        self.assertEqual(gp.imputar_automatica(60.0, c), [(1, 60.0)])

    def test_candidatos_ilegibles_frenan(self):
        for malo in ({**cand(1, 10, 10.0), "fecha": "ayer"}, {**cand(1, 10, 10.0), "saldo": None}, {**cand(1, 10, 10.0), "nro": None}):
            with self.assertRaises(gc.NoCargable) as cm:
                gp.imputar_automatica(5.0, [malo])
            self.assertEqual(cm.exception.codigo, "candidatos")

    def test_acepta_fechas_datetime_y_date(self):
        c = [{**cand(1, 10, 10.0), "fecha": datetime(2026, 11, 10, 9)}, {**cand(2, 9, 10.0), "fecha": date(2026, 11, 9)}]
        self.assertEqual([i for i, _ in gp.imputar_automatica(15.0, c)], [2, 1])


class Duplicado(unittest.TestCase):
    ANTERIOR = {"id": 1700, "nro": 102090, "fecha": "2026-11-28T09:30:00", "importe": 121000.4}

    def test_frena_con_el_detalle_para_preguntar(self):
        e = rechaza(self, propuesta(), "posible_duplicado", ref=ref_base(pagos_parecidos=[self.ANTERIOR]))
        self.assertIsInstance(e, gp.PagoNoCargable)
        self.assertEqual(e.detalle, {"id": 1700, "nro": 102090, "fecha": "2026-11-28", "importe": 121000.4})
        self.assertIn("28/11/2026", e.mensaje)
        self.assertIn("102090", e.mensaje)

    def test_con_confirmacion_se_carga_y_queda_marcado(self):
        plan = gp.planificar(propuesta(confirmar_duplicado=True), ref_base(pagos_parecidos=[self.ANTERIOR]), AHORA)
        self.assertEqual(plan.duplicado_de, {"id": 1700, "nro": 102090, "fecha": "2026-11-28", "importe": 121000.4})
        self.assertTrue(any("102090" in a for a in plan.avisos))
        self.assertEqual(plan.resumen()["duplicado_de"]["id"], 1700)

    def test_solo_el_true_estricto_confirma(self):
        for no in ("true", 1, "si", None):
            rechaza(self, propuesta(confirmar_duplicado=no), "posible_duplicado", ref=ref_base(pagos_parecidos=[self.ANTERIOR]))

    def test_sin_parecidos_no_hay_marca(self):
        plan = gp.planificar(propuesta(), ref_base(), AHORA)
        self.assertIsNone(plan.duplicado_de)

    def test_ventana_de_importe_y_de_dias(self):
        def con(**c): return ref_base(pagos_parecidos=[{**self.ANTERIOR, **c}])
        rechaza(self, propuesta(), "posible_duplicado", ref=con(importe=121001.0))
        rechaza(self, propuesta(), "posible_duplicado", ref=con(importe=120999.0))
        self.assertIsNone(gp.planificar(propuesta(), con(importe=121001.01), AHORA).duplicado_de)
        self.assertIsNone(gp.planificar(propuesta(), con(importe=120998.99), AHORA).duplicado_de)
        rechaza(self, propuesta(), "posible_duplicado", ref=con(fecha="2026-11-28T00:00:00"))
        rechaza(self, propuesta(), "posible_duplicado", ref=con(fecha=datetime(2026, 12, 2, 23, 0)))
        self.assertIsNone(gp.planificar(propuesta(), con(fecha="2026-11-27T23:59:59"), AHORA).duplicado_de)
        self.assertIsNone(gp.planificar(propuesta(), con(fecha="basura"), AHORA).duplicado_de)
        self.assertIsNone(gp.planificar(propuesta(), con(importe=None), AHORA).duplicado_de)

    def test_ventana_de_dias_contra_la_fecha_pedida_no_contra_hoy(self):
        antes = {**self.ANTERIOR, "fecha": "2026-11-20T10:00:00"}
        rechaza(self, propuesta(fecha="2026-11-22"), "posible_duplicado", ref=ref_base(pagos_parecidos=[antes]))
        self.assertIsNone(gp.planificar(propuesta(fecha="2026-11-30"), ref_base(pagos_parecidos=[antes]), AHORA).duplicado_de)

    def test_con_varios_informa_el_mas_reciente(self):
        a = {**self.ANTERIOR, "id": 1, "nro": 1, "fecha": "2026-11-28"}
        b = {**self.ANTERIOR, "id": 2, "nro": 2, "fecha": "2026-11-29"}
        e = rechaza(self, propuesta(), "posible_duplicado", ref=ref_base(pagos_parecidos=[a, b]))
        self.assertEqual(e.detalle["id"], 2)

    def test_los_errores_de_validacion_ganan_al_duplicado(self):
        rechaza(self, propuesta(fecha="2026-12-30"), "fecha", ref=ref_base(pagos_parecidos=[self.ANTERIOR]))
        ref = ref_base(pagos_parecidos=[self.ANTERIOR], objetivo={"id": 9001, "tipo": 1, "suc": 4, "nro": 123, "total": 1.0, "saldo": 1.0})
        rechaza(self, propuesta(), "saldo_menor_al_pago", ref=ref)


def nc(**cambios) -> dict:
    """Una nota de crédito de proveedor cargada como pago con otro medio (como la carga Administración)."""
    p = propuesta(medios=[{"medio": "otro", "importe": 121000.0, "descripcion": "NC 9-990"}], imputacion={"modo": "automatica"},
                  referencia={"tipo": "nota_credito", "punto_venta": 9, "numero": 990})
    p.update(cambios)
    return p


def otro_medio(id=1700, descripcion="NOTA DE CREDITO", importe=5000.0, fecha=datetime(2026, 11, 20, 9, 0), nro=102050) -> dict:
    return {"id": id, "nro": nro, "fecha": fecha, "descripcion": descripcion, "importe": importe}


class PagoConOtroMedio(unittest.TestCase):
    def test_la_nota_de_credito_valida_reproduce_las_filas_del_programa(self):
        plan = gp.planificar(nc(), ref_base(candidatos=[cand(1, 10, 100000.0), cand(2, 12, 50000.0)]), AHORA)
        (m,) = plan.medios
        self.assertEqual((m["medio"], m["tabla"], m["tabla_vinculo"]), ("otro", "otro_medio_de_pago", "otro_medio_de_pago_en_pagos"))
        self.assertEqual(m["fila"], {"des_otro_medio_de_pago": "NC 9-990", "imp_otro_medio_de_pago": 121000.0})
        self.assertEqual(m["vinculo"], {"fk_id_caja": 1})
        self.assertEqual([(x["es_debe"], x["fk_id_plan_de_cuenta"], x["imp_asiento_contable_movimiento"], x["obs_asiento_contable_movimiento"])
                          for x in plan.asiento["movimientos"]], [(True, 89, 121000.0, ""), (False, 198, 121000.0, "")])
        self.assertEqual(plan.asiento["fila"]["des_asiento_contable"], "ORDEN DE PAGO 0001-00102101 PROVEEDOR DE PRUEBA S.A.")
        self.assertEqual(plan.modo, "automatica")
        self.assertEqual([(i["fk_id_comprobante_compra"], i["imp_pago_en_comprobante_compra"]) for i in plan.imputaciones], [(1, 100000.0), (2, 21000.0)])
        self.assertEqual(plan.resumen()["medios"], [{"medio": "otro", "importe": 121000.0, "descripcion": "NC 9-990"}])
        self.assertEqual(set(m["fila"]) | {"id_otro_medio_de_pago"}, set(gp.COLUMNAS["otro_medio_de_pago"]))
        self.assertEqual(set(m["vinculo"]) | {"id_otro_medio_de_pago_en_pago", "fk_id_pago", "fk_id_otro_medio_de_pago"},
                         set(gp.COLUMNAS["otro_medio_de_pago_en_pagos"]))
        for t in ("otro_medio_de_pago", "otro_medio_de_pago_en_pagos"):
            self.assertEqual(set(gp.TIPOS[t]), set(gp.COLUMNAS[t]))

    def test_el_vinculo_se_borra_antes_que_el_medio_y_las_tablas_nuevas_van_despues_del_banco(self):
        t = gp.TABLAS_ESCRITO
        self.assertEqual(t.index("otro_medio_de_pago") + 1, t.index("otro_medio_de_pago_en_pagos"))
        self.assertGreater(t.index("otro_medio_de_pago"), t.index("movimientos_cuenta_bancaria_en_pagos"))
        self.assertLess(t.index("otro_medio_de_pago_en_pagos"), t.index("asientos_contables"))

    def test_otro_va_solo(self):
        for otros in ({"medio": "efectivo", "importe": 1.0}, {"medio": "transferencia", "importe": 1.0, "cuenta_bancaria_id": 11}):
            medios = [{"medio": "otro", "importe": 120999.0, "descripcion": "NC 9-990"}, otros]
            rechaza(self, nc(medios=medios), "otro_solo")
        rechaza(self, nc(medios=[{"medio": "otro", "importe": 60500.0, "descripcion": "a"}] * 2), "medios")

    def test_descripcion_invalida(self):
        def con(d, **extra):
            return nc(medios=[{"medio": "otro", "importe": 121000.0, **({"descripcion": d} if d is not None else {}), **extra}],
                      referencia={"tipo": "recibo", "punto_venta": 9, "numero": 990})
        for d in (None, "", " ", " NC 9-990", "NC 9-990 ", "NC\n9-990", "NC\t9-990", "NC\x009-990", "NC\x7f9", "x" * 201, 5, ["NC"],
                  "NC 9-990\u200b", "\u200bNC 9-990", "NC\u200d9-990", "NC\u00ad9-990", "NC\ufeff9-990"):
            with self.subTest(d=d):
                rechaza(self, con(d), "descripcion_otro")
        gp.planificar(con("x" * 200), ref_base(), AHORA)
        gp.planificar(con("Nota de crédito Ñ 9-990"), ref_base(), AHORA)
        rechaza(self, con("x" * 11), "descripcion_otro", ref=ref_base(largos={gp.LARGO_DESCRIPCION_OTRO: 10}))
        gp.planificar(con("x" * 10), ref_base(largos={gp.LARGO_DESCRIPCION_OTRO: 10}), AHORA)
        # largo leído None (columna sin tope): se usan 200
        rechaza(self, con("x" * 201), "descripcion_otro", ref=ref_base(largos={gp.LARGO_DESCRIPCION_OTRO: None}))
        gp.planificar(con("x" * 200), ref_base(largos={gp.LARGO_DESCRIPCION_OTRO: None}), AHORA)

    def test_la_descripcion_de_una_nota_tiene_que_nombrar_su_numero(self):
        def con(d, **ref):
            return nc(medios=[{"medio": "otro", "importe": 121000.0, "descripcion": d}], **ref)
        for d in ("NOTA DE CREDITO", "NC 9-991", "NC 22-990", "NC 990", "NC 19-990"):
            with self.subTest(d=d):
                rechaza(self, con(d), "descripcion_otro")
        for d in ("NC 9-990", "nc 0009 - 00000990", "NOTA DE CREDITO 9-990 AGOSTO"):
            gp.planificar(con(d), ref_base(), AHORA)
        # con un recibo la descripción es la forma de pago: no tiene que nombrar el número
        gp.planificar(con("TARJETAS", referencia={"tipo": "recibo", "punto_venta": 4, "numero": 12}), ref_base(), AHORA)

    def test_la_referencia_es_obligatoria_con_otro_medio(self):
        for r in (None, "nada"):
            rechaza(self, nc(referencia=r), "referencia")
        p = nc()
        del p["referencia"]
        rechaza(self, p, "referencia")
        gp.planificar(propuesta(), ref_base(), AHORA)     # efectivo no la necesita

    def test_con_cuenta_bancaria_no(self):
        rechaza(self, nc(medios=[{"medio": "otro", "importe": 121000.0, "descripcion": "NC", "cuenta_bancaria_id": 11}]), "cuenta_invalida")

    def test_imputacion_siempre_automatica(self):
        rechaza(self, nc(imputacion=comprobante()), "imputacion_otro")
        rechaza(self, nc(imputacion={"modo": "automatica", "origen_compra": "n8n:7"}), "imputacion_otro")
        rechaza(self, nc(imputacion={"modo": "comprobante", "origen_compra": "n8n:7"}), "imputacion_otro")
        rechaza(self, nc(imputacion={"modo": "automatica", "comprobante_id": 9001}), "imputacion_otro")
        rechaza(self, nc(imputacion=None), "imputacion_otro")
        rechaza(self, nc(imputacion={"modo": "a_cuenta"}), "modo_no_habilitado")

    def test_la_cuenta_otro_tiene_que_ser_la_198_solo_si_el_pago_la_usa(self):
        for cuenta in (199, None, 0):
            with self.subTest(cuenta=cuenta):
                rechaza(self, nc(), "config_contable", ref=ref_base(cuenta_otro=cuenta))
        # regresión: efectivo y transferencia siguen cargando aunque la configuración de «otro» no se haya podido leer
        for p in (propuesta(), mixto(), propuesta(medios=[{"medio": "transferencia", "importe": 121000.0, "cuenta_bancaria_id": 11}])):
            plan = gp.planificar(p, ref_base(cuenta_otro=None), AHORA)
            self.assertNotIn(198, [x["fk_id_plan_de_cuenta"] for x in plan.asiento["movimientos"]])

    def test_repetido_por_el_numero_en_la_descripcion(self):
        for desc in ("NC 9-990", "nc 0009 - 00000990", "NOTA DE CREDITO 9-990", "NOTA DE CREDITO NRO 0009-00000990 DE AGOSTO", "9 -990"):
            with self.subTest(desc=desc):
                e = rechaza(self, nc(), "posible_duplicado", ref=ref_base(otros_medios_recientes=[otro_medio(descripcion=desc)]))
                self.assertEqual((e.detalle["id"], e.detalle["motivo"]), (1700, "numero"))
        for desc in ("NC 22-990", "NC 9-9900", "NC 19-990", "NC 9-99", "NOTA DE CREDITO", "", None, "NC 990"):
            with self.subTest(otra=desc):
                gp.planificar(nc(), ref_base(otros_medios_recientes=[otro_medio(descripcion=desc)]), AHORA)

    def test_repetido_por_el_numero_solo_dentro_de_los_180_dias(self):
        adentro = otro_medio(descripcion="NC 9-990", fecha=datetime(2026, 6, 3))     # 180 días antes del 30/11
        afuera = otro_medio(descripcion="NC 9-990", fecha=datetime(2026, 6, 2))
        rechaza(self, nc(), "posible_duplicado", ref=ref_base(otros_medios_recientes=[adentro]))
        gp.planificar(nc(), ref_base(otros_medios_recientes=[afuera]), AHORA)

    def test_repetido_por_importe_con_otro_medio_a_60_dias_de_la_fecha_del_pago(self):
        for imp, dias, rechaza_ in ((121000.0, 0, True), (121000.9, 60, True), (120999.1, 60, True), (121001.5, 0, False), (121000.0, 61, False)):
            with self.subTest(imp=imp, dias=dias):
                fecha = datetime(2026, 11, 30) - timedelta(days=dias)
                ref = ref_base(otros_medios_recientes=[otro_medio(descripcion="TARJETAS", importe=imp, fecha=fecha)])
                if rechaza_:
                    self.assertEqual(rechaza(self, nc(), "posible_duplicado", ref=ref).detalle["motivo"], "importe")
                else:
                    gp.planificar(nc(), ref, AHORA)
        # la ventana es alrededor de la fecha del pago (la de la nota), no de hoy
        antes = otro_medio(descripcion="X", importe=121000.0, fecha=datetime(2026, 10, 1))
        rechaza(self, nc(fecha="2026-11-05"), "posible_duplicado", ref=ref_base(otros_medios_recientes=[antes]))

    def test_repetido_por_importe_cargado_en_los_ultimos_60_dias_aunque_la_fec_pago_este_lejos(self):
        # Administración atrasa fec_pago hasta 44 días: el repetido se ve por la fecha de carga
        lejos = datetime(2026, 8, 1)
        for carga, rechaza_ in ((datetime(2026, 11, 30), True), (datetime(2026, 10, 1), True), (datetime(2026, 9, 30), False), (None, False),
                                (datetime(2026, 12, 5), False)):
            with self.subTest(carga=carga):
                e = {**otro_medio(descripcion="X", importe=121000.0, fecha=lejos), "carga": carga}
                if rechaza_:
                    self.assertEqual(rechaza(self, nc(), "posible_duplicado", ref=ref_base(otros_medios_recientes=[e])).detalle["motivo"], "importe")
                else:
                    gp.planificar(nc(), ref_base(otros_medios_recientes=[e]), AHORA)
        # otro importe no es repetido aunque sea reciente
        gp.planificar(nc(), ref_base(otros_medios_recientes=[{**otro_medio(importe=5.0, fecha=lejos), "carga": datetime(2026, 11, 29)}]), AHORA)

    def test_confirmar_duplicado_lo_deja_pasar_y_avisa(self):
        ref = ref_base(otros_medios_recientes=[otro_medio(descripcion="NC 9-990")])
        plan = gp.planificar(nc(confirmar_duplicado=True), ref, AHORA)
        self.assertEqual((plan.duplicado_de["id"], plan.duplicado_de["motivo"]), (1700, "numero"))
        self.assertTrue(any("pago parecido" in a for a in plan.avisos))
        rechaza(self, nc(confirmar_duplicado="si"), "posible_duplicado", ref=ref)

    def test_el_numero_pesa_mas_que_el_importe_y_el_pago_parecido_comun_tambien_frena(self):
        ref = ref_base(otros_medios_recientes=[otro_medio(id=1, descripcion="NC 9-990", fecha=datetime(2026, 11, 1), importe=1.0),
                                               otro_medio(id=2, descripcion="X", importe=121000.0, fecha=datetime(2026, 11, 29))])
        self.assertEqual(rechaza(self, nc(), "posible_duplicado", ref=ref).detalle["id"], 1)
        parecido = {"id": 5, "nro": 9, "fecha": datetime(2026, 11, 29), "importe": 121000.0}
        self.assertEqual(rechaza(self, nc(), "posible_duplicado", ref=ref_base(pagos_parecidos=[parecido])).detalle["id"], 5)

    def test_referencia_mal_armada(self):
        for r in ("NC 9-990", {"tipo": "factura", "punto_venta": 9, "numero": 990}, {"tipo": "nota_credito", "punto_venta": 0, "numero": 990},
                  {"tipo": "nota_credito", "punto_venta": 9}, {"tipo": "nota_credito", "punto_venta": "x", "numero": 990}, []):
            with self.subTest(r=r):
                rechaza(self, nc(referencia=r), "referencia")
        gp.planificar(nc(referencia={"tipo": "recibo", "punto_venta": 4, "numero": 12}), ref_base(), AHORA)

    def test_nota_mayor_que_la_deuda_queda_a_favor(self):
        plan = gp.planificar(nc(), ref_base(candidatos=[cand(1, 10, 40000.0)]), AHORA)
        self.assertEqual((plan.imputado, plan.a_favor), (40000.0, 81000.0))
        self.assertTrue(any("a favor" in a for a in plan.avisos))

    def test_sin_candidatos_todo_a_cuenta(self):
        plan = gp.planificar(nc(), ref_base(candidatos=[]), AHORA)
        self.assertEqual((plan.imputaciones, plan.imputado, plan.a_favor), ([], 0.0, 121000.0))

    def test_nota_de_credito_comprobante_con_saldo_sin_aplicar_frena(self):
        pendiente = {"id": 77, "tipo": 2, "suc": 9, "nro": 12, "saldo": 5000.0}
        e = rechaza(self, nc(), "nc_comprobante_pendiente", ref=ref_base(nc_pendientes=[pendiente]))
        self.assertEqual(e.detalle["comprobantes"], [pendiente])
        for saldo in (1.0, 0.0, -1.0, 0.5):     # hasta $1 se considera aplicada
            gp.planificar(nc(), ref_base(nc_pendientes=[{**pendiente, "saldo": saldo}]), AHORA)
        rechaza(self, nc(), "nc_comprobante_pendiente", ref=ref_base(nc_pendientes=[{**pendiente, "saldo": -5000.0}]))
        # solo se mira con otro medio
        gp.planificar(propuesta(), ref_base(nc_pendientes=[pendiente]), AHORA)

    def test_nota_ya_cargada_como_comprobante_frena(self):
        ya = {"id": 88, "tipo": 2, "suc": 9, "nro": 990}
        e = rechaza(self, nc(), "nc_ya_cargada_como_comprobante", ref=ref_base(nc_cargada=ya))
        self.assertEqual(e.detalle, ya)
        gp.planificar(propuesta(), ref_base(nc_cargada=ya), AHORA)


if __name__ == "__main__":
    unittest.main()
