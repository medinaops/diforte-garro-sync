"""Compara una cotización escrita por el bot en una COPIA de la base contra una cargada por una persona. Solo lectura.
Los textos (cliente, conceptos) no se muestran: solo su forma. Ver garro_cotizaciones.py.

    python comparar_cotizaciones.py --base gestion_prueba --humano 123 --bot 456
        La de la persona tiene que tener al menos un renglón de concepto.
    python comparar_cotizaciones.py --perfil [--base NOMBRE]
        Cuenta cómo se guardan las columnas sin confirmar, los largos máximos y las claves con secuencia.

Sale con código 1 si hay diferencias inesperadas.
"""

from __future__ import annotations

import argparse
import os
import sys

import garro_cotizaciones as gct
import garro_escritor as ge
import garro_sync as g

AQUI = os.path.dirname(os.path.abspath(__file__))
TABLAS = tuple(gct.COLUMNAS)
ESPERADAS = {"fec_presupuesto", "fec_vig_presupuesto", "fk_id_operario", "porc_desc_presupuesto", "cliente_presupuesto",
             "fec_cambio_estado_presupuesto", "obs_presupuesto", "estado_presupuesto", "fk_id_cliente",
             "can_item_presupuesto", "porc_iva_item_presupuesto", "imp_neto_item_presupuesto", "des_concepto_presupuesto"}


def forma(valor) -> str:
    if isinstance(valor, str):
        return "''" if valor == "" else f"texto({len(valor)})"
    return "NULL" if valor is None else repr(valor)


def leer_cotizacion(cur, cotizacion_id: int) -> dict:
    def filas(tabla: str, donde: str, param) -> list[dict]:
        columnas = gct.COLUMNAS[tabla]
        cur.execute(f"SELECT {', '.join(columnas)} FROM public.{tabla} WHERE {donde} ORDER BY {columnas[0]}", (param,))
        return [dict(zip(columnas, r)) for r in cur.fetchall()]

    s = {"presupuestos": filas("presupuestos", "id_presupuesto = %s", cotizacion_id),
         "presupuestos_x_clientes": filas("presupuestos_x_clientes", "fk_id_presupuesto = %s", cotizacion_id),
         "items_presupuesto": filas("items_presupuesto", "fk_id_presupuesto = %s", cotizacion_id)}
    s["conceptos_x_items_presupuesto"] = filas("conceptos_x_items_presupuesto", "fk_id_item_presupuesto = ANY(%s)",
                                               [i["id_item_presupuesto"] for i in s["items_presupuesto"]])
    s["conceptos_presupuestos"] = filas("conceptos_presupuestos", "id_concepto_presupuesto = ANY(%s)",
                                        [v["fk_id_concepto_presupuesto"] for v in s["conceptos_x_items_presupuesto"]])
    return s


def total(cotizacion: dict) -> float:
    return gct.total_de([{"fila": i} for i in cotizacion["items_presupuesto"]],
                        cotizacion["presupuestos"][0]["porc_desc_presupuesto"] or 0)


def comparar(humano: dict, bot: dict) -> dict:
    """{"lineas": [(tabla, columna, persona, bot, estado)], "inesperadas": n, "problemas": [...]}. De las tablas con varias
    filas se compara el conjunto de valores: los del bot tienen que estar entre los de la persona."""
    problemas = []
    for nombre, c in (("persona", humano), ("bot", bot)):
        if len(c["presupuestos"]) != 1 or len(c["presupuestos_x_clientes"]) != 1:
            problemas.append(f"La cotización de la {nombre} no existe o no tiene un único cliente.")
        if not c["conceptos_x_items_presupuesto"]:
            problemas.append(f"La cotización de la {nombre} no tiene renglones de concepto.")
    if len(bot["items_presupuesto"]) != len(bot["conceptos_x_items_presupuesto"]) or \
            len(bot["conceptos_presupuestos"]) != len(bot["conceptos_x_items_presupuesto"]):
        problemas.append("En la del bot hay renglones sin su propio concepto.")
    if problemas:
        return {"lineas": [], "inesperadas": 0, "problemas": problemas}
    lineas, inesperadas = [], 0
    for tabla in TABLAS:
        for columna in gct.COLUMNAS[tabla][1:]:
            if columna in ("fk_id_presupuesto", "fk_id_item_presupuesto", "fk_id_concepto_presupuesto"):
                continue
            vh, vb = ({repr(f[columna]): f[columna] for f in c[tabla]} for c in (humano, bot))
            estado = "IGUAL" if set(vb) <= set(vh) else "ESPERADA" if columna in ESPERADAS else "DISTINTA"
            inesperadas += estado == "DISTINTA"
            lineas.append((tabla, columna, *(" | ".join(sorted({forma(x) for x in v.values()})[:4]) for v in (vh, vb)), estado))
    return {"lineas": lineas, "inesperadas": inesperadas, "problemas": []}


def perfil(cur) -> None:
    def contar(titulo: str, sql: str, params=()) -> None:
        cur.execute(sql, params)
        print(f"{titulo}:")
        for fila in cur.fetchall():
            print("   ", " | ".join(str(x) for x in fila))
    contar("Recordatorio, observación y nota (cantidad)", """
        SELECT CASE WHEN fec_recordatorio_presupuesto IS NULL THEN 'fec_recordatorio NULL' ELSE 'fec_recordatorio con fecha' END,
               CASE WHEN des_recordatorio_presupuesto IS NULL THEN 'des_recordatorio NULL' WHEN des_recordatorio_presupuesto = ''
                    THEN 'des_recordatorio vacio' ELSE 'des_recordatorio con texto' END,
               CASE WHEN obs_presupuesto IS NULL THEN 'obs NULL' WHEN obs_presupuesto = '' THEN 'obs vacia' ELSE 'obs con texto' END,
               CASE WHEN nota_presupuesto IS NULL THEN 'nota NULL' WHEN nota_presupuesto = '' THEN 'nota vacia' ELSE 'nota con texto' END,
               count(*), max(id_presupuesto) FROM presupuestos GROUP BY 1, 2, 3, 4 ORDER BY 5 DESC""")
    contar("dias_entrega en las últimas 100 cotizaciones (valor, cantidad)", """
        SELECT dias_entrega, count(*) FROM (SELECT dias_entrega FROM presupuestos ORDER BY id_presupuesto DESC LIMIT 100) u
        GROUP BY 1 ORDER BY 2 DESC LIMIT 10""")
    contar("Columnas: tipo, largo máximo, admite NULL y si tiene valor por defecto", """
        SELECT table_name, column_name, data_type, character_maximum_length, is_nullable, column_default IS NOT NULL
        FROM information_schema.columns WHERE table_schema = 'public' AND table_name = ANY(%s)
        ORDER BY table_name, ordinal_position""", (list(TABLAS),))
    contar("Conceptos usados por más de un renglón (cantidad)", """
        SELECT count(*) FROM (SELECT fk_id_concepto_presupuesto FROM conceptos_x_items_presupuesto GROUP BY 1 HAVING count(*) > 1) r""")
    contar("Renglones de concepto con texto y precio repetidos dentro de la misma cotización (cantidad de casos)", """
        SELECT count(*) FROM (SELECT i.fk_id_presupuesto, c.des_concepto_presupuesto, i.imp_neto_item_presupuesto
          FROM items_presupuesto i JOIN conceptos_x_items_presupuesto x ON x.fk_id_item_presupuesto = i.id_item_presupuesto
          JOIN conceptos_presupuestos c ON c.id_concepto_presupuesto = x.fk_id_concepto_presupuesto
          GROUP BY 1, 2, 3 HAVING count(*) > 1) r""")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Compara una cotización del bot (en una copia) con una de una persona")
    ap.add_argument("--base", help="la base (la copia); por defecto GARRO_BASE")
    ap.add_argument("--humano", type=int)
    ap.add_argument("--bot", type=int)
    ap.add_argument("--perfil", action="store_true")
    ap.add_argument("--config", default=os.path.join(AQUI, g.ARCHIVO_CONFIG))
    args = ap.parse_args(argv)
    if not args.perfil and (args.humano is None or args.bot is None):
        ap.error("hace falta --humano y --bot (o --perfil)")
    try:
        sys.stdout.reconfigure(errors="replace")
    except (AttributeError, OSError):
        pass
    try:
        con = ge.conectar_garro(g.leer_archivo(args.config), solo_lectura=True, base=args.base)
        try:
            cur = con.cursor()
            if args.perfil:
                perfil(cur)
                return 0
            humano, bot = leer_cotizacion(cur, args.humano), leer_cotizacion(cur, args.bot)
        finally:
            con.rollback()
            con.close()
        r = comparar(humano, bot)
        for p in r["problemas"]:
            print(f"PROBLEMA: {p}")
        for tabla, columna, vh, vb, estado in r["lineas"]:
            print(f"{estado:<9} {tabla}.{columna}  persona={vh}  bot={vb}")
        if not r["problemas"]:
            print(f"Renglones: persona={len(humano['items_presupuesto'])} bot={len(bot['items_presupuesto'])}. "
                  f"Total: persona={total(humano):.2f} bot={total(bot):.2f}")
            print("RESULTADO:", f"{r['inesperadas']} DIFERENCIA(S) INESPERADA(S)" if r["inesperadas"]
                  else "IGUAL EN TODO LO QUE TENÍA QUE SER IGUAL")
        return 1 if r["problemas"] or r["inesperadas"] else 0
    except Exception as e:
        g.escribir_traza()
        print(f"ERROR: {g.traducir_error(e, 'origen')}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
