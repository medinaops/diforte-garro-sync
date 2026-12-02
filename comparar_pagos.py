"""Compara, fila por fila, una orden de pago cargada por el bot en una COPIA de la base contra una cargada por una
persona en el programa. Solo lectura. Sirve para la primera prueba del escritor de pagos (garro_pagos.py): si las filas
del bot no son las del programa, la receta está mal.

Uso (en el servidor, carpeta del programa):
    python comparar_pagos.py --base gestion_prueba --humano 123 --bot 456
        --humano: id del pago que cargó una persona (en la base real o, con --base-humano, en otra)
        --bot:    id del pago que cargó el bot en la copia (lo muestra `garro_escritor.py --archivo ... --escribir`)
    python comparar_pagos.py --perfil [--base NOMBRE]
        Cuenta, sin mostrar textos, cómo se guardan las columnas que todavía no están confirmadas.

Las columnas que se espera que difieran (claves, usuario, fechas, número, importes, razón social) se listan aparte. Todo
lo demás tiene que ser idéntico; si no, sale con código 1. Los dos pagos tienen que ser del mismo tipo de medios
(solo efectivo, solo transferencia o los dos).
"""

from __future__ import annotations

import argparse
import os
import sys

import garro_escritor as ge
import garro_pagos as gp
import garro_sync as g

AQUI = os.path.dirname(os.path.abspath(__file__))
MEDIOS = {"efectivo": "efectivo_medio_de_pago", "transferencia": "movimientos_cuentas_bancarias", "otro": "otro_medio_de_pago"}
VINCULOS = {"efectivo": "efectivo_medio_de_pago_en_pagos", "transferencia": "movimientos_cuenta_bancaria_en_pagos",
            "otro": "otro_medio_de_pago_en_pagos"}
# Claves foráneas hacia filas que el bot creó con otro número.
CLAVES_ENTRE_FILAS = {"fk_id_pago", "fk_id_efectivo_medio_de_pago", "fk_id_movimiento_cuenta_bancaria", "fk_id_asiento_contable",
                      "fk_id_comprobante_compra", "fk_id_otro_medio_de_pago"}
ESPERADAS = {
    "fk_id_operario", "fk_id_proveedor", "fec_pago", "fec_carga_pago", "nro_pago", "fecha", "fec_movimiento_cuenta_bancaria",
    "fec_asiento_contable", "nro_grupo_asiento_contable", "des_asiento_contable", "imp_efectivo_medio_de_pago",
    "imp_movimiento_cuenta_bancaria", "imp_otro_medio_de_pago", "des_otro_medio_de_pago",
}
TEXTOS_LIBRES = {"des_otro_medio_de_pago", "nro_movimiento_cuenta_bancaria", "obs_movimiento_cuenta_bancaria", "obs_pago", "des_asiento_contable",
                 "obs_asiento_contable_movimiento"}


def forma_de_texto(valor) -> str:
    """Un texto libre se muestra solo por su forma (nulo, vacío o su largo), no por su contenido."""
    if valor is None:
        return "NULL"
    return "''" if valor == "" else f"texto({len(str(valor))})"


def mostrar(columna: str, valor) -> str:
    return forma_de_texto(valor) if columna in TEXTOS_LIBRES else repr(valor)


def medios_de(pago: dict) -> tuple[str, ...]:
    """Los medios con fila y vínculo, en el orden efectivo, transferencia."""
    return tuple(m for m in MEDIOS if pago["filas"].get(MEDIOS[m]) and pago["filas"].get(VINCULOS[m]))


def comparar(humano: dict, bot: dict) -> dict:
    """Compara dos pagos leídos con `leer_pago`. Devuelve {"lineas": [...], "inesperadas": n, "problemas": [...]}.
    Cada línea: (tabla, columna, valor de la persona, valor del bot, "IGUAL" | "ESPERADA" | "DISTINTA" | "INFORMATIVA")."""
    problemas = []
    medios_h, medios_b = medios_de(humano), medios_de(bot)
    for nombre, pago, medios in (("persona", humano, medios_h), ("bot", bot, medios_b)):
        if not pago["filas"].get("pagos"):
            problemas.append(f"No existe el pago de la {nombre}.")
        if not medios:
            problemas.append(f"El pago de la {nombre} no tiene ningún medio (efectivo, transferencia u otro) con su vínculo.")
        for tabla in ("pagos", "asientos_contables", *MEDIOS.values(), *VINCULOS.values()):
            n = len(pago["filas"].get(tabla, []))
            if n > 1:
                problemas.append(f"El pago de la {nombre} tiene {n} filas en {tabla}.")
        if len(pago["filas"].get("asientos_contables", [])) != 1:
            problemas.append(f"El pago de la {nombre} no tiene exactamente un asiento.")
        for tabla, n in pago["otras"].items():
            problemas.append(f"Del pago de la {nombre} cuelgan {n} fila(s) de {tabla}: otra receta que no está relevada.")
    if not problemas and medios_h != medios_b:
        problemas.append(f"No se pueden comparar: los medios de la persona son {', '.join(medios_h)} y los del bot, {', '.join(medios_b)}.")
    if problemas:
        return {"lineas": [], "inesperadas": 0, "problemas": problemas}

    lineas, inesperadas = [], 0
    tablas = ["pagos"] + [t for m in medios_h for t in (MEDIOS[m], VINCULOS[m])] + ["asientos_contables"]
    for tabla in tablas:
        fh, fb = humano["filas"][tabla][0], bot["filas"][tabla][0]
        for columna in gp.COLUMNAS[tabla]:
            if columna == gp.COLUMNAS[tabla][0] or columna in CLAVES_ENTRE_FILAS:
                continue
            vh, vb = fh.get(columna), fb.get(columna)
            if vh == vb:
                estado = "IGUAL"
            elif columna in ESPERADAS:
                estado = "ESPERADA"
            else:
                estado = "DISTINTA"
                inesperadas += 1
            lineas.append((tabla, columna, mostrar(columna, vh), mostrar(columna, vb), estado))

    # Los movimientos del asiento: mismo lado y cuenta, en el mismo orden (los importes son los de cada pago).
    forma = lambda p: [(m["es_debe"], m["es_haber"], m["fk_id_plan_de_cuenta"], m["obs_asiento_contable_movimiento"])  # noqa: E731
                       for m in p["movimientos"]]
    igual = forma(humano) == forma(bot)
    lineas.append(("asientos_contables_movimientos", "lado, cuenta y observación de cada movimiento", f"{len(humano['movimientos'])} mov.",
                   f"{len(bot['movimientos'])} mov.", "IGUAL" if igual else "DISTINTA"))
    inesperadas += not igual
    # Los importes del asiento cierran en los dos (debe = haber) y el debe es el total de los medios.
    for nombre, p in (("persona", humano), ("bot", bot)):
        debe = sum(round(float(m["imp_asiento_contable_movimiento"]) * 100) for m in p["movimientos"] if m["es_debe"])
        haber = sum(round(float(m["imp_asiento_contable_movimiento"]) * 100) for m in p["movimientos"] if m["es_haber"])
        cierra = debe == haber
        lineas.append(("asientos_contables_movimientos", f"debe = haber ({nombre})", "", "", "IGUAL" if cierra else
                       ("INFORMATIVA" if nombre == "persona" else "DISTINTA")))
        inesperadas += (not cierra) and nombre == "bot"

    # Reglas de forma que valen para el bot (en la persona son informativas).
    for nombre, p in (("persona", humano), ("bot", bot)):
        pago = p["filas"]["pagos"][0]
        reglas = []
        reglas.append(("pagos", "fec_carga_pago >= fec_pago", pago["fec_carga_pago"] >= pago["fec_pago"]))
        for medio in medios_h:
            vinculo = p["filas"][VINCULOS[medio]][0]
            reglas.append((VINCULOS[medio], f"fk_id_caja == {gp.CAJA}", vinculo["fk_id_caja"] == gp.CAJA))
            fila = p["filas"][MEDIOS[medio]][0]
            if medio == "otro":
                d = fila["des_otro_medio_de_pago"]
                reglas.append(("otro_medio_de_pago", "descripción de 1 a 200 caracteres, sin espacios en los bordes",
                               isinstance(d, str) and d == d.strip() and 1 <= len(d) <= 200))
                reglas.append(("asientos_contables_movimientos", f"haber a la cuenta {gp.CUENTA_OTRO}",
                               any(m["es_haber"] and m["fk_id_plan_de_cuenta"] == gp.CUENTA_OTRO for m in p["movimientos"])))
                continue
            columna = "fecha" if medio == "efectivo" else "fec_movimiento_cuenta_bancaria"
            reglas.append((MEDIOS[medio], f"{columna} == pagos.fec_pago", fila[columna] == pago["fec_pago"]))
        asiento = p["filas"]["asientos_contables"][0]
        reglas.append(("asientos_contables", "fec_asiento_contable == pagos.fec_pago", asiento["fec_asiento_contable"] == pago["fec_pago"]))
        reglas.append(("asientos_contables", "fk_id_operario == pagos.fk_id_operario", asiento["fk_id_operario"] == pago["fk_id_operario"]))
        for imp in p["imputaciones"]:
            esperado = round(float(imp["imp_pago_en_comprobante_compra"]) / gp.IVA_FACTOR, 2)
            reglas.append(("pagos_en_comprobantes_compras", "imp_neto = round(imp / 1,21; 2)",
                           abs(float(imp["imp_neto_pago_en_comprobante_compra"]) - esperado) <= 0.0051))
            reglas.append(("pagos_en_comprobantes_compras", "es_saldo_pago_anterior falso", imp["es_saldo_pago_anterior"] is False))
        for tabla, texto, cumple in reglas:
            lineas.append((tabla, f"{texto} ({nombre})", "", "", "IGUAL" if cumple else ("INFORMATIVA" if nombre == "persona" else "DISTINTA")))
            inesperadas += (not cumple) and nombre == "bot"
    return {"lineas": lineas, "inesperadas": inesperadas, "problemas": []}


def leer_pago(cur, pago_id: int) -> dict:
    """Las filas del pago, sus medios, vínculos y asiento como diccionarios por columna; sus movimientos del asiento y sus
    imputaciones; y la cantidad de filas de otras tablas (cheques, otros medios, notas de crédito...) que cuelgan del pago."""
    def filas(tabla: str, donde: str, params) -> list[dict]:
        columnas = gp.COLUMNAS[tabla]
        cur.execute(f"SELECT {', '.join(columnas)} FROM public.{tabla} WHERE {donde}", params)
        return [dict(zip(columnas, r)) for r in cur.fetchall()]

    salida: dict = {"filas": {}, "movimientos": [], "imputaciones": [], "otras": {}}
    salida["filas"]["pagos"] = filas("pagos", "id_pago = %s", (pago_id,))
    for medio, tabla in MEDIOS.items():
        vinculos = filas(VINCULOS[medio], "fk_id_pago = %s", (pago_id,))
        clave = ge.CLAVE_DEL_MEDIO[medio]
        salida["filas"][VINCULOS[medio]] = vinculos
        ids = [v[clave] for v in vinculos]
        salida["filas"][tabla] = filas(tabla, f"{gp.COLUMNAS[tabla][0]} = ANY(%s)", (ids,)) if ids else []
    salida["filas"]["asientos_contables"] = filas("asientos_contables", "fk_id_pago = %s", (pago_id,))
    asientos = [a["id_asiento_contable"] for a in salida["filas"]["asientos_contables"]]
    if asientos:
        salida["movimientos"] = filas("asientos_contables_movimientos", "fk_id_asiento_contable = ANY(%s) ORDER BY id_asiento_contable_movimiento", (asientos,))
    salida["imputaciones"] = filas("pagos_en_comprobantes_compras", "fk_id_pago = %s ORDER BY id_pago_en_comprobante_compra", (pago_id,))
    cur.execute("""SELECT c.table_name FROM information_schema.columns AS c
                   JOIN information_schema.tables AS t ON t.table_schema = c.table_schema AND t.table_name = c.table_name
                   WHERE c.table_schema = 'public' AND t.table_type = 'BASE TABLE' AND c.column_name = 'fk_id_pago' ORDER BY 1""")
    for (tabla,) in cur.fetchall():
        if tabla in gp.COLUMNAS:
            continue
        cur.execute(f'SELECT count(*) FROM public."{tabla}" WHERE fk_id_pago = %s', (pago_id,))
        n = cur.fetchone()[0]
        if n:
            salida["otras"][tabla] = n
    return salida


def imprimir(resultado: dict) -> None:
    if resultado["problemas"]:
        for p in resultado["problemas"]:
            print(f"PROBLEMA: {p}")
        return
    ancho = max(len(f"{t}.{c}") for t, c, *_ in resultado["lineas"])
    for tabla, columna, vh, vb, estado in resultado["lineas"]:
        print(f"{estado:<11} {tabla + '.' + columna:<{ancho}}  persona={vh}  bot={vb}")
    print()
    print("RESULTADO:", "IGUAL EN TODO LO QUE TENÍA QUE SER IGUAL" if not resultado["inesperadas"]
          else f"{resultado['inesperadas']} DIFERENCIA(S) INESPERADA(S)")


def perfil(cur) -> None:
    """Cuenta cómo se guardan las columnas sin confirmar de las órdenes de pago, sin mostrar ningún texto."""
    def contar(titulo: str, sql: str) -> None:
        cur.execute(sql)
        print(f"{titulo}:")
        for fila in cur.fetchall():
            print("   ", " | ".join(str(x) for x in fila))
    contar("Órdenes de pago: tipo, sucursal 1 o no, obs (cantidad)",
           """SELECT fk_id_tipo_pago, nro_suc_pago = 1, CASE WHEN obs_pago IS NULL THEN 'obs NULL' WHEN obs_pago = '' THEN 'obs vacia'
                       WHEN obs_pago = ' ' THEN 'obs un espacio' ELSE 'obs con texto' END, count(*)
              FROM pagos GROUP BY 1, 2, 3 ORDER BY 4 DESC""")
    contar("Órdenes de pago: el momento de la carga contra el de la fecha (cantidad)",
           """SELECT CASE WHEN fec_carga_pago < fec_pago THEN 'carga antes' WHEN fec_carga_pago::date = fec_pago::date THEN 'mismo dia'
                         ELSE 'otro dia' END, count(*) FROM pagos GROUP BY 1 ORDER BY 2 DESC""")
    contar("Movimiento bancario de una orden de pago: forma de nro y obs (cantidad)",
           """SELECT CASE WHEN b.nro_movimiento_cuenta_bancaria IS NULL THEN 'nro NULL' WHEN b.nro_movimiento_cuenta_bancaria = '' THEN 'nro vacio'
                        ELSE 'nro con texto' END,
                     CASE WHEN b.obs_movimiento_cuenta_bancaria IS NULL THEN 'obs NULL' WHEN b.obs_movimiento_cuenta_bancaria = '' THEN 'obs vacia'
                        ELSE 'obs con texto' END,
                     CASE WHEN b.fec_visado_movimiento_cuenta_bancaria IS NULL THEN 'sin visar' ELSE 'visado' END, count(*)
              FROM movimientos_cuenta_bancaria_en_pagos v
              JOIN movimientos_cuentas_bancarias b ON b.id_movimiento_cuenta_bancaria = v.fk_id_movimiento_cuenta_bancaria
              GROUP BY 1, 2, 3 ORDER BY 4 DESC""")
    contar("Movimiento bancario de una orden de pago: cuenta, plan y tipo (cantidad)",
           """SELECT b.fk_id_cuenta_bancaria, b.fk_id_plan_de_cuenta, b.tipo_movimiento_cuenta_bancaria, count(*)
              FROM movimientos_cuenta_bancaria_en_pagos v
              JOIN movimientos_cuentas_bancarias b ON b.id_movimiento_cuenta_bancaria = v.fk_id_movimiento_cuenta_bancaria GROUP BY 1, 2, 3""")
    contar("Efectivo de una orden de pago: moneda, equivalente, caja y es_ctacte (cantidad)",
           """SELECT e.fk_id_moneda, e.imp_equivalente_peso, e.fk_id_caja, e.es_ctacte, count(*)
              FROM efectivo_medio_de_pago_en_pagos v
              JOIN efectivo_medio_de_pago e ON e.id_efectivo_medio_de_pago = v.fk_id_efectivo_medio_de_pago GROUP BY 1, 2, 3, 4""")
    contar("Asientos de órdenes de pago: modulo, visado, manual y es_ctacte (cantidad)",
           """SELECT modulo IS NULL, visado, manual, es_ctacte, nro_orden_manual_asiento_contable IS NULL, count(*)
              FROM asientos_contables WHERE fk_id_pago IS NOT NULL GROUP BY 1, 2, 3, 4, 5""")
    contar("Imputaciones hechas al guardar una orden de pago: es_saldo_pago_anterior y neto = importe / 1,21 (cantidad)",
           """SELECT x.es_saldo_pago_anterior, abs(x.imp_neto_pago_en_comprobante_compra - round((x.imp_pago_en_comprobante_compra / 1.21)::numeric, 2)) <= 0.01, count(*)
              FROM pagos_en_comprobantes_compras x WHERE x.imp_neto_pago_en_comprobante_compra <> 0 GROUP BY 1, 2""")
    contar("Numeración: mayor nro_pago de la sucursal 1 y cantidad de números repetidos",
           """SELECT max(nro_pago), (SELECT count(*) FROM (SELECT nro_pago FROM pagos WHERE nro_suc_pago = 1 GROUP BY 1 HAVING count(*) > 1) r)
              FROM pagos WHERE nro_suc_pago = 1""")
    contar("Configuración contable: columnas de planes_de_cuentas_config con «efectivo» (nombres)",
           """SELECT column_name FROM information_schema.columns WHERE table_schema = 'public'
              AND table_name = 'planes_de_cuentas_config' AND column_name LIKE '%efectivo%' ORDER BY 1""")
    contar("Claves primarias con valor por defecto (el escritor deja que las ponga la base)",
           """SELECT c.relname, pg_get_expr(d.adbin, d.adrelid) IS NOT NULL AS tiene_default
              FROM pg_class c JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum = 1
              LEFT JOIN pg_attrdef d ON d.adrelid = c.oid AND d.adnum = 1
              WHERE c.relname IN ('pagos', 'efectivo_medio_de_pago_en_pagos', 'movimientos_cuenta_bancaria_en_pagos') AND c.relkind = 'r' ORDER BY 1""")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Compara una orden de pago del bot (en una copia) con una de una persona")
    ap.add_argument("--base", help="la base (la copia) donde está el pago del bot; por defecto GARRO_BASE")
    ap.add_argument("--humano", type=int, help="id del pago que cargó una persona")
    ap.add_argument("--bot", type=int, help="id del pago que cargó el bot")
    ap.add_argument("--base-humano", help="base del pago de la persona, si no es la misma (por ejemplo, la real)")
    ap.add_argument("--perfil", action="store_true", help="cuenta cómo se guardan las columnas sin confirmar (solo lectura)")
    ap.add_argument("--config", default=os.path.join(AQUI, g.ARCHIVO_CONFIG))
    args = ap.parse_args(argv)
    if not args.perfil and (args.humano is None or args.bot is None):
        ap.error("hace falta --humano y --bot (o --perfil)")
    try:
        sys.stdout.reconfigure(errors="replace")
    except (AttributeError, OSError):
        pass
    try:
        cfg = g.leer_archivo(args.config)
        if args.perfil:
            con = ge.conectar_garro(cfg, solo_lectura=True, base=args.base)
            try:
                perfil(con.cursor())
                con.rollback()
            finally:
                con.close()
            return 0
        con_bot = ge.conectar_garro(cfg, solo_lectura=True, base=args.base)
        con_humano = con_bot if not args.base_humano else ge.conectar_garro(cfg, solo_lectura=True, base=args.base_humano)
        try:
            humano = leer_pago(con_humano.cursor(), args.humano)
            bot = leer_pago(con_bot.cursor(), args.bot)
            con_bot.rollback()
            con_humano.rollback()
        finally:
            con_bot.close()
            if con_humano is not con_bot:
                con_humano.close()
        resultado = comparar(humano, bot)
        imprimir(resultado)
        return 1 if resultado["problemas"] or resultado["inesperadas"] else 0
    except Exception as e:
        g.escribir_traza()
        print(f"ERROR: {g.traducir_error(e, 'origen')}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
