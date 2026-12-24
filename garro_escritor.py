"""Carga de comprobantes de compra, movimientos de fondos y órdenes de pago en Gestión Integral: escritor.

Escribe en la base del programa lo que planificaron `garro_cargas.py` (compras), `garro_movimientos.py` (egresos
de fondos en efectivo o por transferencia) y `garro_pagos.py` (órdenes de pago a proveedores), igual que lo hace el programa cuando una persona los carga a mano. Es la única parte de garro-sync que escribe en Garro, así que está encerrada:

  - APAGADA por defecto: hace falta `CARGAS=1` en el .env, y para escribir de verdad también `CARGAS_REAL=1`
    (además del interruptor del lado de Supabase). Sin las dos llaves, todo se procesa en seco.
  - Todo o nada: cada comprobante va en UNA transacción con las tablas bloqueadas; si algo no cierra, ROLLBACK.
  - Antes de escribir se verifica que la estructura de las tablas sea exactamente la de la receta y que no haya
    triggers ni reglas. Lo que no está confirmado, no se escribe.
  - La base real solo se escribe por la cola de Supabase (`--pasada`); a mano solo contra una copia de la base, salvo una
    cotización pedida por producción (`garro_cotizaciones.habilitada_en_real`).

Uso:
    python garro_escritor.py --pasada                         # lo que hace la tarea de cada 5 minutos
    python garro_escritor.py --estructura                     # prueba la instalación (solo lectura)
    python garro_escritor.py --archivo carga.json             # planifica una carga (compra o movimiento) en solo lectura
    python garro_escritor.py --archivo carga.json --escribir --base OTRA   # la escribe en una COPIA de la base
    python garro_escritor.py --deshacer N [--confirmar]       # borra lo que escribió la carga N
"""

from __future__ import annotations

import argparse
import errno
import hashlib
import json
import os
import sys
import re
import time
from datetime import date, datetime, timedelta
from decimal import Decimal

import garro_cargas as gc
import garro_cotizaciones as gct
import garro_movimientos as gm
import garro_pagos as gp
import garro_sync as g

AQUI = os.path.dirname(os.path.abspath(__file__))
DIARIO = os.path.join(AQUI, "cargas-diario.jsonl")
ARCHIVO_LOCK = os.path.join(AQUI, "cargas.lock")

OPERARIO_POR_DEFECTO = "botcompras"
POR_PASADA_DEFECTO = 5
POR_PASADA_MAXIMO = 5
TOLERANCIA_TOTAL = 0.01
TOLERANCIA_ASIENTO = 0.005
LOCK_TABLAS = ("LOCK TABLE comprobantes_compras, asientos_contables, pagos_en_comprobantes_compras "
               "IN SHARE ROW EXCLUSIVE MODE")
# Un movimiento de fondos solo necesita que nadie dé de alta otro mientras se buscan duplicados. Las tablas de sus
# medios (efectivo y movimientos bancarios) también las escriben los recibos y los pagos del programa: no se bloquean,
# para no frenarlos; la carga las relee y las verifica antes de confirmar.
LOCK_TABLAS_MOVIMIENTO = "LOCK TABLE movimientos_fondos IN SHARE ROW EXCLUSIVE MODE"
# Una orden de pago bloquea las tablas que escribe y de las que lee saldos: `pagos` (la numeración y el repetido), los
# asientos (el número del mes), las imputaciones y los comprobantes (el saldo que se paga).
LOCK_TABLAS_PAGO = ("LOCK TABLE pagos, asientos_contables, pagos_en_comprobantes_compras, comprobantes_compras "
                    "IN SHARE ROW EXCLUSIVE MODE")
CLASE_COMPRA, CLASE_MOVIMIENTO, CLASE_PAGO = "compra", gm.CLASE, gp.CLASE
CLASES_DE_LA_COLA = (CLASE_COMPRA, CLASE_MOVIMIENTO, CLASE_PAGO)
# Las clases que se piden a la cola, en el orden de la función; si el servidor no conoce alguna, se pide con menos.
CLASES_SIN_PAGO = (CLASE_COMPRA, CLASE_MOVIMIENTO)
COLUMNAS_TODAS = {**gc.COLUMNAS, **gm.COLUMNAS, **gp.COLUMNAS, **gct.COLUMNAS}
# Las cotizaciones NO son una clase de la cola: se simulan, se escriben en una copia de prueba (--archivo --base) o, solo
# las que pide producción (`gct.habilitada_en_real`), en la base real (--archivo --escribir sin --base).
CLASE_COTIZACION = gct.CLASE
LOCK_TABLAS_COTIZACION = "LOCK TABLE presupuestos IN SHARE ROW EXCLUSIVE MODE"
# Id en el diario de una cotización escrita en la base real: no tiene número de cola.
RE_CARGA_REAL = re.compile(r"real-[0-9]{1,12}")

# Orden de las tablas hijas en `escrito` (y, al revés, el de borrado).
TABLAS_ESCRITO = (
    "comprobantes_compras", "items_comprobantes_compras", "conceptos_compras",
    "conceptos_x_items_comprobantes_compras", "regimenes_especiales_x_comprobantes_compras",
    "asientos_contables", "asientos_contables_movimientos", "pagos_en_comprobantes_compras",
)


class ErrorEstructura(Exception):
    """La estructura de la base del programa no es la de la receta: no se escribe nada."""


class ErrorPlan(Exception):
    """Una fila del plan no trae exactamente las columnas esperadas."""


class ColaSinFunciones(Exception):
    """Supabase todavía no tiene las funciones de la cola de cargas."""


class ErrorCola(Exception):
    """La cola de Supabase rechazó una transición (la función devolvió false)."""


class ErrorDiario(Exception):
    """No se pudo anotar en el diario local: sin diario no se escribe en Garro."""


class ErrorDeshacer(Exception):
    def __init__(self, codigo: str, mensaje: str):
        super().__init__(mensaje)
        self.codigo = codigo
        self.mensaje = mensaje


def _ahora_txt() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _verdadero(valor) -> bool:
    """Solo un booleano verdadero cuenta: cualquier otra cosa (texto, número, NULL) se trata como falso."""
    return valor is True


def _corto(e: BaseException) -> str:
    primera = (str(e).splitlines() or [""])[0]
    return f"{type(e).__name__}: {primera}"[:240]


# ------------------------------------------------------------------ conexión

# Comentario que garro_copia.py le deja a cada copia de prueba que crea: es lo que la distingue de cualquier otra base.
MARCA_COPIA = "Copia de prueba de garro-sync"


def exigir_copia_marcada(cfg: dict[str, str], base: str) -> None:
    """Toda ESCRITURA con --base exige que esa base sea una copia hecha por garro_copia.py (lleva su marca como
    comentario de la base), no solo que el nombre lo parezca. Se mira desde la base configurada, solo lectura."""
    if str(base).strip().lower() == str(cfg.get("GARRO_BASE", "")).strip().lower():
        raise g.ErrorSync("Esa es la base real: solo se escribe en una copia de prueba.")
    con = conectar_garro(cfg, solo_lectura=True)
    try:
        with con.cursor() as cur:
            cur.execute("SELECT shobj_description(d.oid, 'pg_database') FROM pg_database AS d WHERE d.datname = %s", (base,))
            fila = cur.fetchone()
        con.rollback()
    finally:
        con.close()
    if fila is None or not str(fila[0] or "").startswith(MARCA_COPIA):
        raise g.ErrorSync(f"La base {base} no es una copia de prueba de este programa (no tiene su marca): no se escribe nada. "
                          "Las copias se crean con garro_copia.py --crear.")


def conectar_garro(cfg: dict[str, str], solo_lectura: bool, base: str | None = None):
    """Conexión a la base del programa. Mismas credenciales y codificación que la copia; `base` pisa GARRO_BASE."""
    import psycopg2
    g.validar_origen(cfg)
    if base is not None and not solo_lectura:
        exigir_copia_marcada(cfg, base)
    try:
        con = psycopg2.connect(
            host=cfg["GARRO_HOST"], port=int(cfg["GARRO_PUERTO"]), dbname=base or cfg["GARRO_BASE"],
            user=cfg["GARRO_USUARIO"], password=cfg["GARRO_PASSWORD"],
            connect_timeout=20, application_name="garro_sync (cargas)",
            # Como opciones de la sesión y no con SET: un ROLLBACK deshace un SET, y estos topes tienen que
            # valer en todas las transacciones de la conexión.
            # Los keepalive: si la conexión se corta sin cierre limpio, el servidor suelta la sesión (y sus
            # bloqueos) en segundos en vez de dejarla colgada frenando las grabaciones del programa.
            options="-c lock_timeout=5s -c statement_timeout=60s -c tcp_keepalives_idle=30 -c tcp_keepalives_interval=10",
        )
    except UnicodeDecodeError as e:
        raise g.ErrorSync(g.mensaje_rechazo_origen(g.decodificar_error_conexion(e))) from e
    con.set_session(readonly=solo_lectura, autocommit=False)
    with con.cursor() as cur:
        cur.execute("SHOW server_encoding")
        server_encoding = cur.fetchone()[0]
    con.rollback()
    encoding = cfg.get("GARRO_ENCODING") or ("WIN1252" if server_encoding == "SQL_ASCII" else server_encoding)
    con.set_client_encoding(encoding)
    return con


# ------------------------------------------------------------------ estructura

def verificar_estructura(cur, columnas: dict | None = None, tipos: dict | None = None) -> dict[str, int | None]:
    """Las tablas que se tocan tienen EXACTAMENTE las columnas (y tipos) de la receta, sin triggers ni reglas.
    Cada receta (compras, movimientos de fondos) verifica solo sus tablas: un cambio en una no frena la otra.
    Devuelve los largos máximos de las columnas de texto: {"tabla.columna": largo o None}."""
    columnas = gc.COLUMNAS if columnas is None else columnas
    tipos = gc.TIPOS if tipos is None else tipos
    tablas = list(columnas)
    cur.execute("""SELECT table_name, column_name, character_maximum_length, data_type FROM information_schema.columns
                   WHERE table_schema = 'public' AND table_name = ANY(%s)""", (tablas,))
    reales: dict[str, set[str]] = {t: set() for t in tablas}
    largos: dict[str, int | None] = {}
    problemas = []
    for tabla, columna, largo, tipo in cur.fetchall():
        reales[tabla].add(columna)
        largos[f"{tabla}.{columna}"] = largo
        esperado = tipos.get(tabla, {}).get(columna)
        if isinstance(esperado, tuple):
            if tipo not in esperado:
                problemas.append(f"{tabla}.{columna}: es {tipo} y se esperaba {' o '.join(esperado)}")
        elif esperado is not None and tipo != esperado:
            problemas.append(f"{tabla}.{columna}: es {tipo} y se esperaba {esperado}")
    for tabla, esperadas in columnas.items():
        if not reales[tabla]:
            problemas.append(f"{tabla}: la tabla no existe")
            continue
        faltan, sobran = sorted(set(esperadas) - reales[tabla]), sorted(reales[tabla] - set(esperadas))
        if faltan:
            problemas.append(f"{tabla}: faltan columnas {', '.join(faltan)}")
        if sobran:
            problemas.append(f"{tabla}: columnas de más {', '.join(sobran)}")
    cur.execute("""SELECT c.relname, t.tgname FROM pg_trigger t
                   JOIN pg_class c ON c.oid = t.tgrelid JOIN pg_namespace n ON n.oid = c.relnamespace
                   WHERE NOT t.tgisinternal AND n.nspname = 'public' AND c.relname = ANY(%s)""", (tablas,))
    problemas += [f"{t}: tiene un trigger ({n})" for t, n in cur.fetchall()]
    cur.execute("SELECT tablename, rulename FROM pg_rules WHERE schemaname = 'public' AND tablename = ANY(%s)", (tablas,))
    problemas += [f"{t}: tiene una regla ({n})" for t, n in cur.fetchall()]
    if problemas:
        raise ErrorEstructura("La base del programa no coincide con la receta: " + "; ".join(problemas))
    return largos


# ------------------------------------------------------------------ referencias

_MEDIOS_DE_PAGO = """
    SELECT cp.fk_id_pago AS pago, ch.imp_cheque::numeric AS imp
      FROM cheques_en_pagos AS cp JOIN cheques AS ch ON ch.id_cheque = cp.fk_id_cheque
    UNION ALL
    SELECT ep.fk_id_pago, e.imp_efectivo_medio_de_pago::numeric * coalesce(nullif(e.imp_equivalente_peso, 0), 1)::numeric
      FROM efectivo_medio_de_pago_en_pagos AS ep
      JOIN efectivo_medio_de_pago AS e ON e.id_efectivo_medio_de_pago = ep.fk_id_efectivo_medio_de_pago
    UNION ALL
    SELECT mp.fk_id_pago, mb.imp_movimiento_cuenta_bancaria::numeric
      FROM movimientos_cuenta_bancaria_en_pagos AS mp
      JOIN movimientos_cuentas_bancarias AS mb ON mb.id_movimiento_cuenta_bancaria = mp.fk_id_movimiento_cuenta_bancaria
    UNION ALL
    SELECT op.fk_id_pago, o.imp_otro_medio_de_pago::numeric
      FROM otro_medio_de_pago_en_pagos AS op
      JOIN otro_medio_de_pago AS o ON o.id_otro_medio_de_pago = op.fk_id_otro_medio_de_pago
    UNION ALL
    SELECT cpp.fk_id_pago, chp.imp_cheque_propio::numeric
      FROM cheques_propios_en_pagos AS cpp
      JOIN cheques_propios AS chp ON chp.id_cheque_propio = cpp.fk_id_cheque_propio
"""

_PAGOS_DEL_PROVEEDOR = f"""
    WITH medios AS (
      SELECT m.pago, sum(m.imp) AS imp FROM ({_MEDIOS_DE_PAGO}) AS m GROUP BY 1
    ), imputado AS (
      SELECT x.fk_id_pago AS pago, sum(x.imp_pago_en_comprobante_compra)::numeric AS imp
      FROM pagos_en_comprobantes_compras AS x GROUP BY 1
    )
    SELECT p.id_pago, p.fec_pago, round(coalesce(medios.imp, 0) - coalesce(imputado.imp, 0), 2)
    FROM pagos AS p
    LEFT JOIN medios ON medios.pago = p.id_pago
    LEFT JOIN imputado ON imputado.pago = p.id_pago
    WHERE p.fk_id_proveedor = %s
    ORDER BY p.id_pago
"""


def _fecha_de(propuesta: dict) -> date | None:
    try:
        return date.fromisoformat(str(propuesta.get("fecha")))
    except ValueError:
        return None


def leer_referencias(cur, propuesta, ahora: datetime, cfg: dict[str, str], largos: dict[str, int | None]) -> gc.Referencias:
    """Lo que el planificador necesita saber de la base, leído dentro de la transacción de la carga.
    (`ahora` no se usa hoy: queda en la firma porque las referencias se leen «a esa hora».)"""
    p = propuesta if isinstance(propuesta, dict) else {}

    cur.execute("SELECT id_proveedor, cuit_proveedor, raz_soc_proveedor, nom_fan_proveedor, es_activo FROM proveedores")
    todos = [{"id": r[0], "cuit": r[1], "razon_social": r[2], "fantasia": r[3], "activo": _verdadero(r[4])}
             for r in cur.fetchall()]
    proveedores = gc.proveedores_de(p, todos)

    tipo = None
    tipo_id = gc._entero(p.get("tipo_garro_id"))
    if tipo_id is not None:
        cur.execute("""SELECT id_tipo_comprobante_compra, des_tipo_comprobante_compra, es_ctacte
                       FROM tipos_comprobantes_compras WHERE id_tipo_comprobante_compra = %s""", (tipo_id,))
        fila = cur.fetchone()
        if fila:
            tipo = {"id": fila[0], "descripcion": fila[1], "es_ctacte": _verdadero(fila[2])}

    cur.execute("SELECT id_operario FROM operarios WHERE nombre_usuario = %s AND habilitado",
                (cfg.get("CARGAS_OPERARIO", OPERARIO_POR_DEFECTO),))
    filas = cur.fetchall()
    operario_id = filas[0][0] if len(filas) == 1 else None

    cur.execute("SELECT fk_id_plan_de_cuenta_proveedor, fk_id_plan_de_cuenta_creditofiscal FROM planes_de_cuentas_config")
    filas = cur.fetchall()
    cuenta_proveedores, cuenta_credito = (filas[0][0], filas[0][1]) if len(filas) == 1 else (None, None)

    cur.execute("SELECT id_plan_de_cuenta, es_activo, imputable FROM planes_de_cuentas")
    cuentas = {r[0]: {"activa": _verdadero(r[1]), "imputable": _verdadero(r[2])} for r in cur.fetchall()}

    cur.execute("SELECT id_cuenta_imputacion_item_compra FROM cuentas_imputacion_items_compras")
    categorias = {r[0] for r in cur.fetchall()}

    cur.execute("SELECT id_regimen_especial, fk_id_tipo_regimen_compra, fk_id_plan_de_cuenta FROM regimenes_especiales")
    regimenes = {r[0]: {"tipo": r[1], "cuenta": r[2]} for r in cur.fetchall()}

    duplicados: list[int] = []
    numero = gc._entero(p.get("numero"))
    unico = proveedores[0] if len(proveedores) == 1 else None
    numeracion, remitos_dia = None, []
    if unico is not None and p.get("numerar") == gc.NUMERAR_SIGUIENTE and tipo_id == gc.TIPO_REMITO_X and numero is None:
        # Dentro de la transacción y con las tablas ya bloqueadas: una carga a mano simultánea no puede chocar.
        numeracion = siguiente_numero_remito(cur, unico["id"], gc._entero(p.get("punto_venta")))
        numero = numeracion["numero"]
        fecha_numerada = _fecha_de(p)
        if fecha_numerada is not None:
            remitos_dia = remitos_del_dia(cur, unico["id"], fecha_numerada)
    if unico is not None and numero is not None:
        # De cualquier tipo y punto de venta: es a propósito conservador (el equipo a veces carga con otro punto).
        cur.execute("""SELECT id_comprobante_compra FROM comprobantes_compras
                       WHERE estado_comprobante_compra = 'activo' AND fk_id_proveedor = %s
                         AND nro_comprobante_compra = %s ORDER BY 1""", (unico["id"], numero))
        duplicados = [r[0] for r in cur.fetchall()]

    siguiente_grupo = None
    fecha = _fecha_de(p)
    if fecha is not None:
        desde = datetime(fecha.year, fecha.month, 1)
        hasta = datetime(fecha.year + (fecha.month == 12), fecha.month % 12 + 1, 1)
        cur.execute("""SELECT coalesce(max(nro_grupo_asiento_contable), 0) + 1 FROM asientos_contables
                       WHERE fec_asiento_contable >= %s AND fec_asiento_contable < %s""", (desde, hasta))
        siguiente_grupo = cur.fetchone()[0]

    pagos_a_cuenta: list[dict] = []
    if tipo is not None and tipo["es_ctacte"] and unico is not None:
        medios_sin_contemplar = g.contar_sin_copiar(cur)
        if medios_sin_contemplar:
            raise gc.NoCargable(
                "medios_sin_contemplar",
                "En el programa se usan medios de pago que la carga no contempla ("
                + ", ".join(sorted(medios_sin_contemplar)) + "): los restos de los pagos saldrían mal.")
        cur.execute("SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                    "WHERE n.nspname = 'public' AND c.relkind = 'r' AND c.relname = 'notas_creditos_compras_en_pagos'")
        if cur.fetchone() is None:
            raise ErrorEstructura("La base del programa no coincide con la receta: falta la tabla notas_creditos_compras_en_pagos.")
        cur.execute(_PAGOS_CON_NC, (unico["id"],))
        con_nc = pagos_con_nc_saldados(cur.fetchall())
        cur.execute(_PAGOS_DEL_PROVEEDOR, (unico["id"],))
        for pago, fec_pago, resto in cur.fetchall():
            resto = gc.r2(float(resto))
            if resto > 0 and pago not in con_nc:
                pagos_a_cuenta.append({"id": pago, "fecha": fec_pago, "resto": resto})

    return gc.Referencias(
        proveedores=proveedores, tipo=tipo, operario_id=operario_id, cuenta_proveedores=cuenta_proveedores,
        cuenta_credito_fiscal=cuenta_credito, cuentas=cuentas, categorias=categorias, regimenes=regimenes,
        duplicados=duplicados, siguiente_grupo=siguiente_grupo, pagos_a_cuenta=pagos_a_cuenta, numeracion=numeracion,
        remitos_del_dia=remitos_dia, largos=dict(largos))


# Total de un comprobante en centavos, releído de sus renglones y percepciones (la misma cuenta que verificar_escrito).
# `c` es la tabla de comprobantes.
_TOTAL_DEL_COMPROBANTE_CENTAVOS = """round((
      coalesce((SELECT sum(i.can_item_comprobante_compra::numeric * i.imp_neto_item_comprobante_compra::numeric
                           * (1 + i.porc_desc_item_comprobante_compra::numeric / 100)
                           * (1 + c.porc_desc_comprobante_compra::numeric / 100)
                           * (1 + i.porc_iva_item_comprobante_compra::numeric / 100))
                FROM items_comprobantes_compras AS i WHERE i.fk_id_comprobante_compra = c.id_comprobante_compra), 0)
    + coalesce((SELECT sum(r.imp_regimen_especial_x_comprobante_compra::numeric)
                FROM regimenes_especiales_x_comprobantes_compras AS r
                WHERE r.fk_id_comprobante_compra = c.id_comprobante_compra), 0)) * 100)"""


def remitos_del_dia(cur, proveedor_id: int, fecha: date, operario_id: int | None = None) -> list[dict]:
    """Remitos X activos del proveedor de esa fecha, con su total en centavos (y, si se pide, solo los del usuario del bot)."""
    filtro, params = ("", ())
    if operario_id is not None:
        filtro, params = " AND c.fk_id_operario = %s", (operario_id,)
    cur.execute(f"""SELECT c.id_comprobante_compra, c.nro_suc_comprobante_compra, c.nro_comprobante_compra, {_TOTAL_DEL_COMPROBANTE_CENTAVOS}
                    FROM comprobantes_compras AS c
                    WHERE c.estado_comprobante_compra = 'activo' AND c.fk_id_proveedor = %s
                      AND c.fk_id_tipo_comprobante_compra = %s AND c.fec_comprobante_compra::date = %s{filtro} ORDER BY 1""",
                (proveedor_id, gc.TIPO_REMITO_X, fecha, *params))
    return [{"id": r[0], "punto_venta": r[1], "numero": r[2], "centavos": int(r[3])} for r in cur.fetchall()]


def siguiente_numero_remito(cur, proveedor_id: int, punto_venta: int | None) -> dict:
    """Número que le toca a un Remito X del proveedor cuando el papel no lo trae (propuesta.numerar = «siguiente»).
    Punto de venta: el pedido; si no, el del ÚLTIMO Remito X activo del proveedor (el id más alto); si no hay, 1.
    Número: el del último Remito X activo del proveedor con ese punto de venta (por id, no el máximo) + 1, o 1; y si
    el proveedor ya tiene un comprobante ACTIVO con ese número (de cualquier tipo y punto de venta: el mismo criterio de
    choque del chequeo de duplicados) sigue sumando hasta uno libre."""
    base = ("SELECT nro_suc_comprobante_compra, nro_comprobante_compra FROM comprobantes_compras "
            "WHERE estado_comprobante_compra = 'activo' AND fk_id_proveedor = %s AND fk_id_tipo_comprobante_compra = %s")
    if punto_venta is None:
        cur.execute(base + " ORDER BY id_comprobante_compra DESC LIMIT 1", (proveedor_id, gc.TIPO_REMITO_X))
        fila = cur.fetchone()
        punto_venta = int(fila[0]) if fila and fila[0] else 1
        ultimo = fila[1] if fila and fila[0] else None
    else:
        cur.execute(base + " AND nro_suc_comprobante_compra = %s ORDER BY id_comprobante_compra DESC LIMIT 1",
                    (proveedor_id, gc.TIPO_REMITO_X, punto_venta))
        fila = cur.fetchone()
        ultimo = fila[1] if fila else None
    numero = int(ultimo) + 1 if ultimo else 1
    cur.execute("""SELECT DISTINCT nro_comprobante_compra FROM comprobantes_compras
                   WHERE estado_comprobante_compra = 'activo' AND fk_id_proveedor = %s AND nro_comprobante_compra >= %s
                   ORDER BY 1""", (proveedor_id, numero))
    usados = {int(r[0]) for r in cur.fetchall() if r[0] is not None}
    while numero in usados:
        numero += 1
    if not 0 < punto_venta <= 99999 or numero > 99999999:
        raise gc.NoCargable("numerar", "No se pudo asignar un número válido al Remito X.")
    return {"punto_venta": punto_venta, "numero": numero, "numero_lindo": gc.numero_lindo(punto_venta, numero)}


# ------------------------------------------------------------------ escritura

def _insertar(cur, tabla: str, fila: dict, **claves) -> int:
    """INSERT con lista explícita de columnas. La fila del plan más las claves foráneas tienen que dar
    EXACTAMENTE las columnas de la receta (menos la clave primaria, que sale de la secuencia)."""
    repetidas = set(fila) & set(claves)
    if repetidas:
        raise ErrorPlan(f"{tabla}: el plan ya trae {', '.join(sorted(repetidas))}")
    completa = {**fila, **claves}
    pk, *columnas = COLUMNAS_TODAS[tabla]
    if set(completa) != set(columnas):
        faltan, sobran = sorted(set(columnas) - set(completa)), sorted(set(completa) - set(columnas))
        raise ErrorPlan(f"{tabla}: el plan no coincide con la receta (faltan {faltan}, de más {sobran})")
    cur.execute(f'INSERT INTO public."{tabla}" ({", ".join(columnas)}) VALUES ({", ".join(["%s"] * len(columnas))}) '
                f"RETURNING {pk}", [completa[c] for c in columnas])
    return cur.fetchone()[0]


def escribir(cur, plan: gc.Plan) -> dict:
    """Escribe el plan completo (sin commit) y devuelve los ids creados por tabla."""
    escrito: dict[str, list[int]] = {t: [] for t in TABLAS_ESCRITO}
    comprobante = _insertar(cur, "comprobantes_compras", plan.comprobante)
    escrito["comprobantes_compras"].append(comprobante)
    for item in plan.items:
        id_item = _insertar(cur, "items_comprobantes_compras", item["fila"], fk_id_comprobante_compra=comprobante)
        id_concepto = _insertar(cur, "conceptos_compras", {"des_concepto_compra": item["concepto"]})
        id_cxi = _insertar(cur, "conceptos_x_items_comprobantes_compras", {},
                           fk_id_item_comprobante_compra=id_item, fk_id_concepto_compra=id_concepto)
        escrito["items_comprobantes_compras"].append(id_item)
        escrito["conceptos_compras"].append(id_concepto)
        escrito["conceptos_x_items_comprobantes_compras"].append(id_cxi)
    for regimen in plan.regimenes:
        escrito["regimenes_especiales_x_comprobantes_compras"].append(
            _insertar(cur, "regimenes_especiales_x_comprobantes_compras", regimen, fk_id_comprobante_compra=comprobante))
    if plan.asiento:
        asiento = _insertar(cur, "asientos_contables", plan.asiento["fila"], fk_id_comprobante_compra=comprobante)
        escrito["asientos_contables"].append(asiento)
        for mov in plan.asiento["movimientos"]:
            escrito["asientos_contables_movimientos"].append(
                _insertar(cur, "asientos_contables_movimientos", mov, fk_id_asiento_contable=asiento))
    for imputacion in plan.imputaciones:
        escrito["pagos_en_comprobantes_compras"].append(
            _insertar(cur, "pagos_en_comprobantes_compras", imputacion, fk_id_comprobante_compra=comprobante))
    return escrito


def _ids_hijos(cur, comprobante_id: int) -> dict[str, list[int]]:
    """Lo que HOY cuelga del comprobante, con las mismas claves que `escrito` (listas ordenadas)."""
    def ids(sql: str, *params) -> list[int]:
        cur.execute(sql, params)
        return sorted(r[0] for r in cur.fetchall())

    items = ids("SELECT id_item_comprobante_compra FROM items_comprobantes_compras WHERE fk_id_comprobante_compra = %s",
                comprobante_id)
    cur.execute("""SELECT id_concepto_x_item_comprobante_compra, fk_id_concepto_compra
                   FROM conceptos_x_items_comprobantes_compras WHERE fk_id_item_comprobante_compra = ANY(%s)""", (items,))
    cxi = cur.fetchall()
    asientos = ids("SELECT id_asiento_contable FROM asientos_contables WHERE fk_id_comprobante_compra = %s", comprobante_id)
    return {
        "comprobantes_compras": ids("SELECT id_comprobante_compra FROM comprobantes_compras "
                                    "WHERE id_comprobante_compra = %s", comprobante_id),
        "items_comprobantes_compras": items,
        "conceptos_compras": sorted(r[1] for r in cxi),
        "conceptos_x_items_comprobantes_compras": sorted(r[0] for r in cxi),
        "regimenes_especiales_x_comprobantes_compras": ids(
            "SELECT id_regimen_especial_x_comprobante_compra FROM regimenes_especiales_x_comprobantes_compras "
            "WHERE fk_id_comprobante_compra = %s", comprobante_id),
        "asientos_contables": asientos,
        "asientos_contables_movimientos": ids(
            "SELECT id_asiento_contable_movimiento FROM asientos_contables_movimientos "
            "WHERE fk_id_asiento_contable = ANY(%s)", asientos),
        "pagos_en_comprobantes_compras": ids(
            "SELECT id_pago_en_comprobante_compra FROM pagos_en_comprobantes_compras WHERE fk_id_comprobante_compra = %s",
            comprobante_id),
    }


def _centavos(x) -> int:
    """Importe en centavos enteros (nunca se compara un float contra 0,01)."""
    return int(round(float(x) * 100))


def comparar_asiento(plan: gc.Plan, leidos: list[tuple]) -> None:
    """`leidos`: (cuenta, es_haber, importe) de los movimientos releídos, en orden por id. Tienen que ser
    EXACTAMENTE los del plan (cuenta, lado e importe en centavos, en el mismo orden) y el asiento tiene que cerrar."""
    esperados = [(m["fk_id_plan_de_cuenta"], bool(m["es_haber"]), _centavos(m["imp_asiento_contable_movimiento"]))
                 for m in plan.asiento["movimientos"]]
    reales = [(cuenta, haber is True, _centavos(importe)) for cuenta, haber, importe in leidos]
    if reales != esperados:
        raise AssertionError("Los movimientos del asiento releídos no coinciden con los del plan.")
    haber = sum(c for _, es_haber, c in reales if es_haber)
    debe = sum(c for _, es_haber, c in reales if not es_haber)
    if debe != haber:
        raise AssertionError(f"El asiento no cierra: debe {debe / 100:.2f}, haber {haber / 100:.2f}.")
    if haber != esperados[0][2]:
        raise AssertionError("El haber del asiento no es el del plan.")


def verificar_escrito(cur, plan: gc.Plan, escrito: dict) -> None:
    """Relee lo escrito (misma transacción, antes del COMMIT) y comprueba que cierra. Si no: excepción → ROLLBACK."""
    cid = escrito["comprobantes_compras"][0]
    hijos = _ids_hijos(cur, cid)
    for tabla in TABLAS_ESCRITO:
        if hijos[tabla] != sorted(escrito[tabla]):
            raise AssertionError(f"Lo escrito en {tabla} no coincide con lo que quedó en la base.")
    if len(hijos["items_comprobantes_compras"]) != len(plan.items):
        raise AssertionError("La cantidad de renglones escritos no coincide con el plan.")

    cur.execute("""SELECT coalesce(sum(i.can_item_comprobante_compra::numeric * i.imp_neto_item_comprobante_compra::numeric
                                * (1 + i.porc_desc_item_comprobante_compra::numeric / 100)
                                * (1 + c.porc_desc_comprobante_compra::numeric / 100)
                                * (1 + i.porc_iva_item_comprobante_compra::numeric / 100)), 0)
                   FROM comprobantes_compras AS c
                   JOIN items_comprobantes_compras AS i ON i.fk_id_comprobante_compra = c.id_comprobante_compra
                   WHERE c.id_comprobante_compra = %s""", (cid,))
    lineas = float(cur.fetchone()[0])
    cur.execute("""SELECT coalesce(sum(imp_regimen_especial_x_comprobante_compra::numeric), 0)
                   FROM regimenes_especiales_x_comprobantes_compras WHERE fk_id_comprobante_compra = %s""", (cid,))
    total = _centavos(lineas + float(cur.fetchone()[0]))
    if abs(total - _centavos(plan.total)) > 1:
        raise AssertionError(f"El total releído ({total / 100:.2f}) no coincide con el plan ({plan.total:.2f}).")

    if plan.asiento:
        cur.execute("""SELECT fk_id_plan_de_cuenta, es_haber, imp_asiento_contable_movimiento
                       FROM asientos_contables_movimientos WHERE fk_id_asiento_contable = ANY(%s)
                       ORDER BY id_asiento_contable_movimiento""", (hijos["asientos_contables"],))
        comparar_asiento(plan, cur.fetchall())
    elif hijos["asientos_contables"] or hijos["asientos_contables_movimientos"]:
        raise AssertionError("Se escribió un asiento que el plan no tenía.")

    cur.execute("""SELECT coalesce(sum(imp_pago_en_comprobante_compra::numeric), 0)
                   FROM pagos_en_comprobantes_compras WHERE fk_id_comprobante_compra = %s""", (cid,))
    if _centavos(cur.fetchone()[0]) > total + 1:
        raise AssertionError("Las imputaciones de pagos superan el total del comprobante.")


def huella(cur, escrito: dict, tablas: tuple[str, ...] = TABLAS_ESCRITO) -> str:
    """sha256 del contenido de TODAS las filas escritas (columnas de la receta, orden estable por id). Si una
    persona toca cualquiera en el programa, la huella cambia."""
    partes = []
    for tabla in tablas:
        if tabla in gp.TABLAS_HUELLA_OPCIONALES and not escrito.get(tabla):
            continue  # un pago escrito antes de que existieran estas tablas conserva su huella
        pk, *_ = COLUMNAS_TODAS[tabla]
        cur.execute(f'SELECT {", ".join(COLUMNAS_TODAS[tabla])} FROM public."{tabla}" WHERE {pk} = ANY(%s) ORDER BY {pk}',
                    (sorted(escrito[tabla]),))
        partes.append([tabla, [[repr(v) for v in fila] for fila in cur.fetchall()]])
    return hashlib.sha256(json.dumps(partes, ensure_ascii=True).encode("ascii")).hexdigest()


# ------------------------------------------------------------------ movimientos de fondos

# Importe de un movimiento de fondos: la suma de sus tres medios (efectivo por su equivalente en pesos, banco en
# valor absoluto y otro medio), como la migración 666; NULL si no tiene ninguno. `m` es la tabla de movimientos.
_MEDIOS_DEL_MOVIMIENTO = """
      (SELECT count(*) FROM efectivo_medio_de_pago_en_movimientos_fondos v WHERE v.fk_id_movimiento_fondo = m.id_movimiento_fondo)
    + (SELECT count(*) FROM movimientos_cuenta_bancaria_en_movimientos_fondos v WHERE v.fk_id_movimiento_fondo = m.id_movimiento_fondo)
    + (SELECT count(*) FROM otro_medio_de_pago_en_movimientos_fondos v WHERE v.fk_id_movimiento_fondo = m.id_movimiento_fondo)"""
_IMPORTE_DEL_MOVIMIENTO = """
      coalesce((SELECT sum(e.imp_efectivo_medio_de_pago::numeric * coalesce(e.imp_equivalente_peso, 1)::numeric)
                FROM efectivo_medio_de_pago_en_movimientos_fondos AS v
                JOIN efectivo_medio_de_pago AS e ON e.id_efectivo_medio_de_pago = v.fk_id_efectivo_medio_de_pago
                WHERE v.fk_id_movimiento_fondo = m.id_movimiento_fondo), 0)
    + coalesce((SELECT sum(abs(b.imp_movimiento_cuenta_bancaria::numeric))
                FROM movimientos_cuenta_bancaria_en_movimientos_fondos AS v
                JOIN movimientos_cuentas_bancarias AS b ON b.id_movimiento_cuenta_bancaria = v.fk_id_movimiento_cuenta_bancaria
                WHERE v.fk_id_movimiento_fondo = m.id_movimiento_fondo), 0)
    + coalesce((SELECT sum(coalesce(o.imp_otro_medio_de_pago, 0)::numeric)
                FROM otro_medio_de_pago_en_movimientos_fondos AS v
                JOIN otro_medio_de_pago AS o ON o.id_otro_medio_de_pago = v.fk_id_otro_medio_de_pago
                WHERE v.fk_id_movimiento_fondo = m.id_movimiento_fondo), 0)"""
# Los del mismo tipo (todo el historial) y los egresos de cualquier tipo a ±10 días de hoy.
_MOVIMIENTOS_PARECIDOS = f"""
    SELECT m.id_movimiento_fondo, m.fk_id_movimiento_fondo_tipo, m.des_movimiento_fondo, m.fec_movimiento_fondo, m.es_egreso,
           CASE WHEN ({_MEDIOS_DEL_MOVIMIENTO}) = 0 THEN NULL ELSE round(({_IMPORTE_DEL_MOVIMIENTO}), 2) END
    FROM movimientos_fondos AS m
    WHERE m.fec_movimiento_fondo IS NOT NULL
      AND (m.fk_id_movimiento_fondo_tipo = %s OR (m.es_egreso AND abs(m.fec_movimiento_fondo::date - %s::date) <= {gm.DIAS_OTRO_TIPO}))
    ORDER BY m.id_movimiento_fondo
"""


def leer_referencias_movimiento(cur, propuesta, ahora: datetime, cfg: dict[str, str], largos: dict[str, int | None]) -> gm.Referencias:
    """Lo que el planificador de movimientos necesita saber de la base, leído dentro de la transacción de la carga."""
    p = propuesta if isinstance(propuesta, dict) else {}
    tipo = None
    existentes: list[dict] = []
    tipo_id = gc._entero(p.get("tipo_mov_id"))
    if tipo_id is not None:
        cur.execute("""SELECT id_movimiento_fondo_tipo, des_movimiento_fondo_tipo, es_ingreso, es_egreso, genera_asiento
                       FROM movimientos_fondos_tipos WHERE id_movimiento_fondo_tipo = %s""", (tipo_id,))
        fila = cur.fetchone()
        if fila:
            tipo = {"id": fila[0], "descripcion": fila[1], "es_ingreso": fila[2], "es_egreso": fila[3],
                    "genera_asiento": fila[4]}
        if tipo_id in gm.TIPOS_HABILITADOS:
            cur.execute(_MOVIMIENTOS_PARECIDOS, (tipo_id, ahora.date()))
            existentes = [{"id": r[0], "tipo": r[1], "descripcion": r[2], "fecha": r[3], "egreso": r[4],
                           "importe": None if r[5] is None else float(r[5])} for r in cur.fetchall()]

    cur.execute("SELECT id_operario FROM operarios WHERE nombre_usuario = %s AND habilitado",
                (cfg.get("CARGAS_OPERARIO", OPERARIO_POR_DEFECTO),))
    filas = cur.fetchall()
    operario_id = filas[0][0] if len(filas) == 1 else None

    cur.execute("SELECT id_caja, habilitada FROM cajas WHERE id_caja = %s", (gm.CAJA,))
    fila = cur.fetchone()
    caja = {"id": fila[0], "habilitada": fila[1]} if fila else None

    cuenta = None
    cuenta_id = gc._entero(p.get("cuenta_bancaria_id"))
    if cuenta_id is not None:
        cur.execute("""SELECT id_cuenta_bancaria, es_activa, fk_id_plan_de_cuenta FROM cuentas_bancarias
                       WHERE id_cuenta_bancaria = %s""", (cuenta_id,))
        fila = cur.fetchone()
        if fila:
            cuenta = {"id": fila[0], "activa": fila[1], "plan": fila[2]}
    return gm.Referencias(tipo=tipo, operario_id=operario_id, caja=caja, cuenta_bancaria=cuenta,
                          existentes=existentes, largos=dict(largos))


def escribir_movimiento(cur, plan: gm.Plan) -> dict:
    """Escribe el plan de un movimiento (sin commit) y devuelve los ids creados por tabla."""
    escrito: dict = {t: [] for t in gm.TABLAS_ESCRITO}
    movimiento = _insertar(cur, "movimientos_fondos", plan.movimiento)
    escrito["movimientos_fondos"].append(movimiento)
    tabla_medio, tabla_vinculo = plan.tablas_medio
    medio = _insertar(cur, tabla_medio, plan.medio_fila)
    clave_medio = ("fk_id_efectivo_medio_de_pago" if plan.medio == "efectivo" else "fk_id_movimiento_cuenta_bancaria")
    vinculo = _insertar(cur, tabla_vinculo, plan.vinculo, fk_id_movimiento_fondo=movimiento, **{clave_medio: medio})
    escrito[tabla_medio].append(medio)
    escrito[tabla_vinculo].append(vinculo)
    escrito["clase"] = CLASE_MOVIMIENTO
    return escrito


def _ids_hijos_movimiento(cur, movimiento_id: int) -> dict[str, list[int]]:
    """Lo que HOY cuelga del movimiento, con las mismas claves que `escrito` (listas ordenadas)."""
    cur.execute("SELECT id_movimiento_fondo FROM movimientos_fondos WHERE id_movimiento_fondo = %s", (movimiento_id,))
    propio = sorted(r[0] for r in cur.fetchall())
    cur.execute("""SELECT id_efectivo_medio_de_pago_en_movimiento_fondo, fk_id_efectivo_medio_de_pago
                   FROM efectivo_medio_de_pago_en_movimientos_fondos WHERE fk_id_movimiento_fondo = %s""", (movimiento_id,))
    efectivo = cur.fetchall()
    cur.execute("""SELECT id_movimiento_cuenta_bancaria_en_movimiento_fondo, fk_id_movimiento_cuenta_bancaria
                   FROM movimientos_cuenta_bancaria_en_movimientos_fondos WHERE fk_id_movimiento_fondo = %s""", (movimiento_id,))
    banco = cur.fetchall()
    return {
        "movimientos_fondos": propio,
        "efectivo_medio_de_pago": sorted(r[1] for r in efectivo),
        "efectivo_medio_de_pago_en_movimientos_fondos": sorted(r[0] for r in efectivo),
        "movimientos_cuentas_bancarias": sorted(r[1] for r in banco),
        "movimientos_cuenta_bancaria_en_movimientos_fondos": sorted(r[0] for r in banco),
    }


def _esperadas_movimiento(plan: gm.Plan, escrito: dict) -> dict[str, dict]:
    """Las filas completas que tendrían que haber quedado, por tabla: las del plan más las claves entre filas."""
    t_medio, t_vinculo = plan.tablas_medio
    clave_medio = "fk_id_efectivo_medio_de_pago" if plan.medio == "efectivo" else "fk_id_movimiento_cuenta_bancaria"
    mid, medio_id = escrito["movimientos_fondos"][0], escrito[t_medio][0]
    return {
        "movimientos_fondos": {gm.COLUMNAS["movimientos_fondos"][0]: mid, **plan.movimiento},
        t_medio: {gm.COLUMNAS[t_medio][0]: medio_id, **plan.medio_fila},
        t_vinculo: {gm.COLUMNAS[t_vinculo][0]: escrito[t_vinculo][0], "fk_id_movimiento_fondo": mid, clave_medio: medio_id,
                    **plan.vinculo},
    }


def _igual(esperado, leido) -> bool:
    """Un importe se compara en centavos; el resto, tal cual (None incluido)."""
    if isinstance(esperado, float) or isinstance(leido, (float, Decimal)):
        return esperado is not None and leido is not None and _centavos(esperado) == _centavos(leido)
    return esperado == leido


def verificar_movimiento(cur, plan: gm.Plan, escrito: dict) -> None:
    """Relee lo escrito (misma transacción, antes del COMMIT) y comprueba que cierra: cada fila COMPLETA contra la del
    plan (todas las columnas de la receta, con los importes en centavos), los vínculos y que no haya asiento. Si no:
    excepción → ROLLBACK."""
    mid = escrito["movimientos_fondos"][0]
    hijos = _ids_hijos_movimiento(cur, mid)
    for tabla in gm.TABLAS_ESCRITO:
        if hijos[tabla] != sorted(escrito[tabla]):
            raise AssertionError(f"Lo escrito en {tabla} no coincide con lo que quedó en la base.")
    otras = gm.TABLAS_BANCO if plan.medio == "efectivo" else gm.TABLAS_EFECTIVO
    if any(hijos[t] for t in otras):
        raise AssertionError("Quedó escrito un medio de pago que el plan no tenía.")

    for tabla, esperada in _esperadas_movimiento(plan, escrito).items():
        columnas = gm.COLUMNAS[tabla]
        cur.execute(f'SELECT {", ".join(columnas)} FROM public."{tabla}" WHERE {columnas[0]} = %s', (esperada[columnas[0]],))
        filas = cur.fetchall()
        if len(filas) != 1:
            raise AssertionError(f"La fila releída de {tabla} no es una sola.")
        distintas = [c for c, v in zip(columnas, filas[0]) if not _igual(esperada[c], v)]
        if distintas:
            raise AssertionError(f"La fila releída de {tabla} no coincide con el plan ({', '.join(distintas)}).")

    cur.execute("""SELECT count(*) FROM asientos_contables
                   WHERE fk_id_movimiento_fondo = %s OR fk_id_movimiento_cuenta_bancaria = ANY(%s)""",
                (mid, hijos["movimientos_cuentas_bancarias"] or [0]))
    if cur.fetchone()[0]:
        raise AssertionError("Hay un asiento colgado del movimiento: el plan no tenía ninguno.")


# ------------------------------------------------------------------ cotizaciones (en una copia, o las habilitadas en real)

def _es_base_real(cfg: dict[str, str], base: str | None) -> bool:
    return base is None or str(base).strip().lower() == str(cfg.get("GARRO_BASE", "")).strip().lower()


def _escritura_real_encendida(cfg: dict[str, str]) -> bool:
    return all(cfg.get(k, "0").strip() == "1" for k in ("CARGAS", "CARGAS_REAL"))


def _es_carga_real(carga_id) -> bool:
    return isinstance(carga_id, str) and RE_CARGA_REAL.fullmatch(carga_id) is not None


def leer_referencias_cotizacion(cur, propuesta, cfg: dict[str, str], largos: dict[str, int | None]) -> gct.Referencias:
    p = propuesta if isinstance(propuesta, dict) else {}
    cliente_id, cliente, existentes = gc._entero(p.get("cliente_id")), None, []
    if cliente_id is not None:
        cur.execute("SELECT id_cliente, raz_soc_cliente, es_activo FROM clientes WHERE id_cliente = %s", (cliente_id,))
        fila = cur.fetchone()
        cliente = {"id": fila[0], "razon_social": fila[1], "activo": fila[2]} if fila else None
        # Las del cliente y las que nombran al pedido en la observación, sean de quien sean.
        cur.execute("""SELECT p.id_presupuesto, p.obs_presupuesto, p.fec_presupuesto, p.estado_presupuesto,
                              EXISTS (SELECT 1 FROM presupuestos_x_clientes x
                                      WHERE x.fk_id_presupuesto = p.id_presupuesto AND x.fk_id_cliente = %s)
                       FROM presupuestos p
                       WHERE strpos(coalesce(p.obs_presupuesto, ''), %s) > 0
                          OR EXISTS (SELECT 1 FROM presupuestos_x_clientes x
                                     WHERE x.fk_id_presupuesto = p.id_presupuesto AND x.fk_id_cliente = %s)
                       ORDER BY p.id_presupuesto""", (cliente_id, str(p.get("pedido") or "PED-"), cliente_id))
        existentes = [{"id": r[0], "obs": r[1], "fecha": r[2], "estado": r[3], "del_cliente": r[4]} for r in cur.fetchall()]
    cur.execute("SELECT id_operario FROM operarios WHERE nombre_usuario = %s AND habilitado",
                (cfg.get("CARGAS_OPERARIO", OPERARIO_POR_DEFECTO),))
    filas = cur.fetchall()
    operario_id = filas[0][0] if len(filas) == 1 else None
    cur.execute("""SELECT u.dias_entrega FROM (SELECT dias_entrega FROM presupuestos WHERE fk_id_operario IS DISTINCT FROM %s
                                               ORDER BY id_presupuesto DESC LIMIT 50) AS u
                   GROUP BY 1 ORDER BY count(*) DESC, 1 LIMIT 1""", (operario_id,))
    comun = cur.fetchone()
    return gct.Referencias(cliente=cliente, operario_id=operario_id, existentes=existentes, largos=dict(largos),
                           dias_entrega=comun[0] if comun else None)


def escribir_cotizacion(cur, plan: gct.Plan) -> dict:
    """Escribe el plan de una cotización (sin commit) y devuelve los ids creados por tabla."""
    escrito: dict = {t: [] for t in gct.TABLAS_ESCRITO}
    cid = _insertar(cur, "presupuestos", plan.cotizacion)
    escrito["presupuestos"].append(cid)
    escrito["presupuestos_x_clientes"].append(
        _insertar(cur, "presupuestos_x_clientes", {"fk_id_cliente": plan.cliente_id}, fk_id_presupuesto=cid))
    for item in plan.items:
        id_item = _insertar(cur, "items_presupuesto", item["fila"], fk_id_presupuesto=cid)
        id_concepto = _insertar(cur, "conceptos_presupuestos", {"des_concepto_presupuesto": item["concepto"]})
        escrito["items_presupuesto"].append(id_item)
        escrito["conceptos_presupuestos"].append(id_concepto)
        escrito["conceptos_x_items_presupuesto"].append(
            _insertar(cur, "conceptos_x_items_presupuesto", {}, fk_id_concepto_presupuesto=id_concepto,
                      fk_id_item_presupuesto=id_item))
    escrito["clase"] = CLASE_COTIZACION
    return escrito


def _total_cotizacion(con, cotizacion_id: int) -> float | None:
    """Lo que se cobra hoy por esa cotización (IVA y descuentos incluidos), para que quien la pidió la compare con la suya."""
    try:
        cur = con.cursor()
        cur.execute("""SELECT round((sum(i.can_item_presupuesto * i.imp_neto_item_presupuesto
                                * (1 + coalesce(i.porc_iva_item_presupuesto, 0) / 100)
                                * (1 + coalesce(i.porc_desc_item_presupuesto, 0) / 100))
                              * (1 + coalesce(max(p.porc_desc_presupuesto), 0) / 100))::numeric, 2)
                       FROM presupuestos p JOIN items_presupuesto i ON i.fk_id_presupuesto = p.id_presupuesto
                       WHERE p.id_presupuesto = %s""", (cotizacion_id,))
        fila = cur.fetchone()
        return float(fila[0]) if fila and fila[0] is not None else None
    except Exception:
        g.escribir_traza()
        return None


def _ids_hijos_cotizacion(cur, cotizacion_id: int) -> dict[str, list[int]]:
    """Lo que HOY cuelga de la cotización, con las mismas claves que `escrito` (listas ordenadas)."""
    def filas(sql: str, param) -> list[tuple]:
        cur.execute(sql, (param,))
        return cur.fetchall()

    items = sorted(r[0] for r in filas("SELECT id_item_presupuesto FROM items_presupuesto WHERE fk_id_presupuesto = %s", cotizacion_id))
    vinculos = filas("""SELECT id_concepto_x_item_presupuesto, fk_id_concepto_presupuesto FROM conceptos_x_items_presupuesto
                        WHERE fk_id_item_presupuesto = ANY(%s)""", items)
    return {
        "presupuestos": [r[0] for r in filas("SELECT id_presupuesto FROM presupuestos WHERE id_presupuesto = %s", cotizacion_id)],
        "presupuestos_x_clientes": sorted(r[0] for r in filas(
            "SELECT id_presupuesto_x_cliente FROM presupuestos_x_clientes WHERE fk_id_presupuesto = %s", cotizacion_id)),
        "items_presupuesto": items,
        "conceptos_presupuestos": sorted(r[1] for r in vinculos),
        "conceptos_x_items_presupuesto": sorted(r[0] for r in vinculos),
    }


def verificar_cotizacion(cur, plan: gct.Plan, escrito: dict) -> None:
    """Relee TODO lo escrito (misma transacción, antes del COMMIT) contra el plan. Si algo no cierra: excepción → ROLLBACK."""
    cid = escrito["presupuestos"][0]
    hijos = _ids_hijos_cotizacion(cur, cid)
    for tabla in gct.TABLAS_ESCRITO:
        if hijos[tabla] != sorted(escrito[tabla]):
            raise AssertionError(f"Lo escrito en {tabla} no coincide con lo que quedó en la base.")
    esperadas: dict[str, list[dict]] = {
        "presupuestos": [plan.cotizacion],
        "presupuestos_x_clientes": [{"fk_id_cliente": plan.cliente_id, "fk_id_presupuesto": cid}],
        "items_presupuesto": [{**i["fila"], "fk_id_presupuesto": cid} for i in plan.items],
        "conceptos_presupuestos": [{"des_concepto_presupuesto": i["concepto"]} for i in plan.items],
        "conceptos_x_items_presupuesto": [
            {"fk_id_concepto_presupuesto": c, "fk_id_item_presupuesto": i}
            for c, i in zip(escrito["conceptos_presupuestos"], escrito["items_presupuesto"])],
    }
    items_leidos = []
    for tabla, filas in esperadas.items():
        pk, *columnas = gct.COLUMNAS[tabla]
        if len(filas) != len(escrito[tabla]):
            raise AssertionError(f"La cantidad de filas de {tabla} no coincide con el plan.")
        for id_fila, esperada in zip(escrito[tabla], filas):
            cur.execute(f'SELECT {", ".join(columnas)} FROM public."{tabla}" WHERE {pk} = %s', (id_fila,))
            leida = cur.fetchone()
            distintas = [c for c, v in zip(columnas, leida or ()) if not _igual(esperada[c], v)]
            if leida is None or distintas:
                raise AssertionError(f"La fila releída de {tabla} no coincide con el plan ({', '.join(distintas)}).")
            if tabla == "items_presupuesto":
                items_leidos.append({"fila": dict(zip(columnas, leida))})
    if _centavos(gct.total_de(items_leidos, plan.cotizacion["porc_desc_presupuesto"])) != _centavos(plan.total):
        raise AssertionError("El total releído no coincide con el plan.")


def cargar_cotizacion(cfg: dict[str, str], carga: dict, propuesta: dict, en_seco: bool, ahora: datetime, base: str | None) -> dict:
    """Simula una cotización (en cualquier base, solo lectura) o la escribe: en una copia de prueba o, si la pidió
    producción y vino por --archivo (id `real-...`), en la base real."""
    if not en_seco and _es_base_real(cfg, base) and not (
            base is None and _es_carga_real(carga.get("id")) and gct.habilitada_en_real(propuesta)):
        return {"estado": "rechazada", "codigo": "solo_copia",
                "motivo": "Esta cotización no está habilitada en la base real: se escribe en una copia de prueba o se carga a mano."}
    if not en_seco and _es_base_real(cfg, base) and not _escritura_real_encendida(cfg):
        return {"estado": "rechazada", "codigo": "apagada",
                "motivo": "La escritura en la base real está apagada en esta PC (CARGAS y CARGAS_REAL)."}
    nombre_base = _base_de(cfg, base)  # el diario va con el nombre resuelto: es el que busca deshacer
    con, en_commit = None, False
    try:
        con = conectar_garro(cfg, solo_lectura=en_seco, base=base)
        cur = con.cursor()
        largos = verificar_estructura(cur, gct.COLUMNAS, gct.TIPOS)
        if not en_seco:
            cur.execute(LOCK_TABLAS_COTIZACION)
        plan = gct.planificar(propuesta, leer_referencias_cotizacion(cur, propuesta, cfg, largos), ahora)
        if en_seco:
            con.rollback()
            return {"estado": "simulada", "plan": plan.resumen()}
        diario_escribir("intento", carga, nombre_base, total=plan.total)
        escrito = escribir_cotizacion(cur, plan)
        verificar_cotizacion(cur, plan, escrito)
        escrito["huella"] = huella(cur, escrito, gct.TABLAS_ESCRITO)
        en_commit = True
        con.commit()
        en_commit = False
        resultado = {"estado": "cargada", "clase": CLASE_COTIZACION, "cotizacion_id": escrito["presupuestos"][0], "escrito": escrito,
                     "plan": plan.resumen()}
        try:
            diario_escribir("cargada", carga, nombre_base, escrito=escrito)
        except OSError:
            g.escribir_traza()
            resultado["aviso"] = "Quedó escrita, pero no se pudo anotar en el diario local: --deshacer no la va a encontrar."
        return resultado
    except gct.YaCargada as e:
        total = _total_cotizacion(con, e.cotizacion_id)
        _rollback(con)
        return {"estado": "rechazada", "codigo": e.codigo, "cotizacion_id": e.cotizacion_id, "cotizacion_total": total,
                "del_cliente": e.del_cliente, "prueba": e.prueba, "motivo": e.mensaje}
    except gc.NoCargable as e:
        _rollback(con)
        return {"estado": "rechazada", "codigo": e.codigo, "motivo": e.mensaje}
    except ErrorEstructura as e:
        _rollback(con)
        return {"estado": "error", "codigo": "estructura", "motivo": str(e)[:500]}
    except Exception as e:
        g.escribir_traza()
        _rollback(con)
        if en_commit:
            return {"estado": "indeterminado", "codigo": "commit_incierto", "motivo": "No se pudo confirmar si el COMMIT se hizo."}
        return {"estado": "error", "codigo": "excepcion", "motivo": _corto(e)}
    finally:
        if con is not None:
            try:
                con.close()
            except Exception:
                pass


# ------------------------------------------------------------------ órdenes de pago

# Total de un comprobante en centavos con TODO lo que lo compone: renglones con sus descuentos, IVA e impuesto interno
# por unidad, más las percepciones (la fórmula del análisis del 30/11/2026). `c` es la tabla de comprobantes.
_TOTAL_COMPLETO_CENTAVOS = """round((
      coalesce((SELECT sum(i.can_item_comprobante_compra::numeric * (i.imp_neto_item_comprobante_compra::numeric
                           * (1 + i.porc_desc_item_comprobante_compra::numeric / 100)
                           * (1 + c.porc_desc_comprobante_compra::numeric / 100)
                           * (1 + i.porc_iva_item_comprobante_compra::numeric / 100)
                           + coalesce(i.imp_int_item_comprobante_compra, 0)::numeric))
                FROM items_comprobantes_compras AS i WHERE i.fk_id_comprobante_compra = c.id_comprobante_compra), 0)
    + coalesce((SELECT sum(r.imp_regimen_especial_x_comprobante_compra::numeric)
                FROM regimenes_especiales_x_comprobantes_compras AS r
                WHERE r.fk_id_comprobante_compra = c.id_comprobante_compra), 0)) * 100)"""
_IMPUTADO_CENTAVOS = """coalesce((SELECT round(sum(x.imp_pago_en_comprobante_compra::numeric) * 100)
                                 FROM pagos_en_comprobantes_compras AS x
                                 WHERE x.fk_id_comprobante_compra = c.id_comprobante_compra), 0)"""
_COMPROBANTES_CON_SALDO = f"""
    SELECT c.id_comprobante_compra, c.fec_comprobante_compra, c.fk_id_tipo_comprobante_compra, c.nro_suc_comprobante_compra,
           c.nro_comprobante_compra, {_TOTAL_COMPLETO_CENTAVOS}, {_IMPUTADO_CENTAVOS}
    FROM comprobantes_compras AS c
    WHERE c.estado_comprobante_compra = 'activo' AND c.genera_cta_cte IS TRUE AND c.fk_id_proveedor = %s"""
# Pagos del proveedor con notas de crédito (cargadas como comprobante) aplicadas (v1.12.1). Esa tabla no tiene importe: cada
# nota entra ENTERA (su total en valor absoluto: el programa la guarda en negativo) como tope de lo que pudo aportar al pago.
# Resto en centavos = medios + notas − imputado. Antes cualquier fila frenaba para siempre todas las Facturas A del proveedor,
# aunque el pago estuviera imputado entero. Una nota con total calculado en cero (renglones sin importe o con datos nulos)
# podría estar subcontada: frena.
_PAGOS_CON_NC = f"""
    WITH nc_fila AS (
      SELECT n.fk_id_pago AS pago, c.id_comprobante_compra AS cid, abs({_TOTAL_COMPLETO_CENTAVOS}) AS cent
      FROM notas_creditos_compras_en_pagos AS n
      JOIN pagos AS pn ON pn.id_pago = n.fk_id_pago AND pn.fk_id_proveedor = %s
      LEFT JOIN comprobantes_compras AS c ON c.id_comprobante_compra = n.fk_id_comprobante_compra
    ), nc AS (
      SELECT pago, count(*) AS filas, count(cid) AS encontradas,
             sum(CASE WHEN cid IS NOT NULL AND coalesce(cent, 0) = 0 THEN 1 ELSE 0 END) AS en_cero,  -- sin FILTER: Garro es PostgreSQL 9.3
             coalesce(sum(cent), 0) AS cent
      FROM nc_fila GROUP BY 1
    ), medios AS (
      SELECT m.pago, sum(m.imp) AS imp FROM ({_MEDIOS_DE_PAGO}) AS m GROUP BY 1
    ), imputado AS (
      SELECT x.fk_id_pago AS pago, sum(x.imp_pago_en_comprobante_compra)::numeric AS imp
      FROM pagos_en_comprobantes_compras AS x GROUP BY 1
    )
    SELECT p.id_pago, nc.filas, nc.encontradas, nc.en_cero,
           round(coalesce(medios.imp, 0) * 100) + nc.cent - round(coalesce(imputado.imp, 0) * 100)
    FROM pagos AS p
    JOIN nc ON nc.pago = p.id_pago
    LEFT JOIN medios ON medios.pago = p.id_pago
    LEFT JOIN imputado ON imputado.pago = p.id_pago
    ORDER BY 1
"""
# Lo que Garro ignora al imputar (un resto de 1 centavo; ver la receta y RESTO_DESPRECIABLE).
CENTAVOS_IGNORADOS_NC = 1


def pagos_con_nc_saldados(filas) -> set:
    """Ids de los pagos con notas de crédito aplicadas que, aun contando cada nota entera, ya están imputados completos: no
    pueden aplicarse a la factura nueva. Si a alguno le puede quedar saldo, o una nota no se encuentra o da total cero, el
    resto real no se sabe: se frena como antes."""
    saldados = set()
    for pago, filas_nc, encontradas, en_cero, resto_cent in filas:
        if encontradas != filas_nc or en_cero or resto_cent is None or int(resto_cent) > CENTAVOS_IGNORADOS_NC:
            raise gc.NoCargable("medios_sin_contemplar",
                                "El proveedor tiene un pago con una nota de crédito aplicada que todavía puede tener saldo, "
                                "y la carga no sabe repartirlo: se carga a mano.")
        saldados.add(pago)
    return saldados


_COMPROBANTES_POR_ID = f"""
    SELECT c.id_comprobante_compra, c.fec_comprobante_compra, c.fk_id_tipo_comprobante_compra, c.nro_suc_comprobante_compra,
           c.nro_comprobante_compra, {_TOTAL_COMPLETO_CENTAVOS}, {_IMPUTADO_CENTAVOS}
    FROM comprobantes_compras AS c WHERE c.id_comprobante_compra = ANY(%s) ORDER BY 1"""
_PAGOS_PARECIDOS = f"""
    SELECT p.id_pago, p.nro_pago, p.fec_pago,
           (SELECT round(sum(m.imp), 2) FROM ({_MEDIOS_DE_PAGO}) AS m WHERE m.pago = p.id_pago)
    FROM pagos AS p WHERE p.fk_id_proveedor = %s AND p.fec_pago::date BETWEEN %s AND %s ORDER BY 1"""
_OTROS_MEDIOS_DEL_PAGO = """
    SELECT (SELECT count(*) FROM cheques_en_pagos WHERE fk_id_pago = %s)
         + (SELECT count(*) FROM otro_medio_de_pago_en_pagos AS o WHERE o.fk_id_pago = %s AND o.id_otro_medio_de_pago_en_pago <> ALL(%s))
         + (SELECT count(*) FROM cheques_propios_en_pagos WHERE fk_id_pago = %s)
         + (SELECT count(*) FROM notas_creditos_compras_en_pagos WHERE fk_id_pago = %s)"""
CLAVE_DEL_MEDIO = {"efectivo": "fk_id_efectivo_medio_de_pago", "transferencia": "fk_id_movimiento_cuenta_bancaria",
                   "otro": "fk_id_otro_medio_de_pago"}
_OTROS_MEDIOS_DEL_PROVEEDOR = """
    SELECT p.id_pago, p.nro_pago, p.fec_pago, o.des_otro_medio_de_pago, o.imp_otro_medio_de_pago, p.fec_carga_pago
    FROM pagos AS p
    JOIN otro_medio_de_pago_en_pagos AS op ON op.fk_id_pago = p.id_pago
    JOIN otro_medio_de_pago AS o ON o.id_otro_medio_de_pago = op.fk_id_otro_medio_de_pago
    WHERE p.fk_id_proveedor = %s AND (p.fec_pago::date BETWEEN %s AND %s OR p.fec_carga_pago >= %s) ORDER BY 1"""
# Notas de crédito cargadas como comprobante cuyo saldo sigue sin aplicar: total menos lo imputado en pagos (el criterio
# de los candidatos de la automática) y sin ninguna fila en notas_creditos_compras_en_pagos (así las aplica el programa).
_NC_SIN_APLICAR = _COMPROBANTES_CON_SALDO + """ AND c.fk_id_tipo_comprobante_compra = ANY(%s)
    AND c.fec_comprobante_compra >= %s
    AND NOT EXISTS (SELECT 1 FROM notas_creditos_compras_en_pagos AS n WHERE n.fk_id_comprobante_compra = c.id_comprobante_compra)
    ORDER BY 1"""
_NC_YA_CARGADA = """
    SELECT id_comprobante_compra, fk_id_tipo_comprobante_compra, nro_suc_comprobante_compra, nro_comprobante_compra
    FROM comprobantes_compras WHERE fk_id_proveedor = %s AND fk_id_tipo_comprobante_compra = ANY(%s)
      AND nro_suc_comprobante_compra = %s AND nro_comprobante_compra = %s ORDER BY 1"""
# La NC de la referencia ya cargada como comprobante: los mismos tipos de nota de crédito que en el resto del código, activa
# o no (una anulada que coincida también frena: es el lado seguro).
TIPOS_NC_REFERENCIA = gp.TIPOS_NOTA_DE_CREDITO
DIAS_OTROS_MEDIOS = 180


def _comprobante_con_saldo(fila) -> dict:
    cid, fecha, tipo, suc, nro, total, imputado = fila
    return {"id": cid, "fecha": fecha, "tipo": tipo, "suc": suc, "nro": nro, "total": gc.r2(int(total) / 100),
            "saldo": gc.r2((int(total) - int(imputado)) / 100)}


def dependencia_de(carga: dict, payload: dict) -> dict | None:
    """La dependencia de un pago de la cola: {id, estado, modo, comprobante_id, total_plan} o None."""
    dep = carga.get("dependencia") if carga.get("dependencia") is not None else payload.get("dependencia")
    return dep if isinstance(dep, dict) else None


def objetivo_virtual(propuesta: dict, dep: dict) -> dict | None:
    """Para una compra que solo se simuló: un comprobante que todavía no existe, con el saldo del plan de esa compra."""
    total = gc._numero(dep.get("total_plan"))
    if total is None or total <= 0:
        return None
    imp = propuesta.get("imputacion") if isinstance(propuesta.get("imputacion"), dict) else {}
    cid = gc._entero(imp.get("comprobante_id"))
    return {"id": cid if cid is not None else 0, "total": gc.r2(total), "saldo": gc.r2(total)}


def lleva_otro(propuesta) -> bool:
    """Si la propuesta trae un medio «otro» (solo ahí se exigen las tablas de otro medio)."""
    medios = propuesta.get("medios") if isinstance(propuesta, dict) else None
    return isinstance(medios, list) and any(isinstance(m, dict) and m.get("medio") == "otro" for m in medios)


def leer_referencias_pago(cur, propuesta, ahora: datetime, cfg: dict[str, str], largos: dict[str, int | None],
                          dependencia: dict | None = None) -> gp.Referencias:
    """Lo que el planificador de órdenes de pago necesita saber de la base, leído dentro de la transacción de la carga
    (con las tablas ya bloqueadas: el número, el grupo de asiento y los saldos no cambian hasta el COMMIT).
    `dependencia` es la de la cola; con una compra simulada el comprobante a pagar es virtual (saldo = `total_plan`)."""
    p = propuesta if isinstance(propuesta, dict) else {}
    pid = gc.proveedor_garro_id(p)
    proveedor = None
    if pid is not None:
        cur.execute("SELECT id_proveedor, raz_soc_proveedor, es_activo FROM proveedores WHERE id_proveedor = %s", (pid,))
        fila = cur.fetchone()
        if fila:
            proveedor = {"id": fila[0], "razon_social": fila[1], "activo": _verdadero(fila[2])}

    cur.execute("SELECT id_operario FROM operarios WHERE nombre_usuario = %s AND habilitado",
                (cfg.get("CARGAS_OPERARIO", OPERARIO_POR_DEFECTO),))
    filas = cur.fetchall()
    operario_id = filas[0][0] if len(filas) == 1 else None

    cur.execute("SELECT id_caja, habilitada FROM cajas WHERE id_caja = %s", (gp.CAJA,))
    fila = cur.fetchone()
    caja = {"id": fila[0], "habilitada": fila[1]} if fila else None

    cuenta = None
    medios = p.get("medios") if isinstance(p.get("medios"), list) else []
    cuenta_id = next((gc._entero(m.get("cuenta_bancaria_id")) for m in medios
                      if isinstance(m, dict) and m.get("medio") == "transferencia"), None)
    if cuenta_id is not None:
        cur.execute("""SELECT id_cuenta_bancaria, es_activa, fk_id_plan_de_cuenta FROM cuentas_bancarias
                       WHERE id_cuenta_bancaria = %s""", (cuenta_id,))
        fila = cur.fetchone()
        if fila:
            cuenta = {"id": fila[0], "activa": fila[1], "plan": fila[2]}

    # La cuenta de efectivo de la configuración (columna `fk_id_plan_de_cuenta_efectivo`); si no existe, queda en None y frena.
    cuenta_proveedores = cuenta_efectivo = None
    cur.execute("SELECT 1 FROM information_schema.columns WHERE table_schema = 'public' AND table_name = 'planes_de_cuentas_config' "
                "AND column_name = 'fk_id_plan_de_cuenta_efectivo'")
    if cur.fetchone() is not None:
        cur.execute("SELECT fk_id_plan_de_cuenta_proveedor, fk_id_plan_de_cuenta_efectivo FROM planes_de_cuentas_config")
        filas = cur.fetchall()
        if len(filas) == 1:
            cuenta_proveedores, cuenta_efectivo = filas[0][0], filas[0][1]

    # La cuenta del haber de «otro medio»; se exige solo en un pago que lo lleva.
    cuenta_otro = None
    cur.execute("SELECT 1 FROM information_schema.columns WHERE table_schema = 'public' AND table_name = 'planes_de_cuentas_config' "
                "AND column_name = 'fk_id_plan_de_cuenta_otro'")
    if cur.fetchone() is not None:
        cur.execute("SELECT fk_id_plan_de_cuenta_otro FROM planes_de_cuentas_config")
        filas = cur.fetchall()
        if len(filas) == 1:
            cuenta_otro = filas[0][0]

    cur.execute("SELECT coalesce(max(nro_pago), 0) + 1 FROM pagos WHERE nro_suc_pago = %s", (gp.SUCURSAL,))
    siguiente_nro = cur.fetchone()[0]

    fecha = _fecha_de(p)
    siguiente_grupo = None
    if fecha is not None:
        desde = datetime(fecha.year, fecha.month, 1)
        hasta = datetime(fecha.year + (fecha.month == 12), fecha.month % 12 + 1, 1)
        cur.execute("""SELECT coalesce(max(nro_grupo_asiento_contable), 0) + 1 FROM asientos_contables
                       WHERE fec_asiento_contable >= %s AND fec_asiento_contable < %s""", (desde, hasta))
        siguiente_grupo = cur.fetchone()[0]

    objetivo, candidatos, parecidos, otros_medios, nc_pendientes, nc_cargada = None, [], [], [], [], None
    con_otro = lleva_otro(p)
    if proveedor is not None:
        modo = (p.get("imputacion") or {}).get("modo") if isinstance(p.get("imputacion"), dict) else None
        if modo == "automatica":
            cur.execute(_COMPROBANTES_CON_SALDO + " AND c.fk_id_tipo_comprobante_compra <> ALL(%s) ORDER BY 1",
                        (pid, list(gp.TIPOS_NOTA_DE_CREDITO)))
            candidatos = [_comprobante_con_saldo(r) for r in cur.fetchall()]
            candidatos = [c for c in candidatos if c["saldo"] > 0]
        elif modo == "comprobante":
            imp = p["imputacion"]
            dep_estado = dependencia.get("estado") if dependencia else None
            if dependencia and dep_estado == "simulada":
                objetivo = objetivo_virtual(p, dependencia)
            else:
                cid = gc._entero(dependencia.get("comprobante_id")) if dependencia else gc._entero(imp.get("comprobante_id"))
                if cid is not None:
                    cur.execute(_COMPROBANTES_CON_SALDO + " AND c.id_comprobante_compra = %s AND c.fk_id_tipo_comprobante_compra = ANY(%s)",
                                (pid, cid, list(gp.TIPOS_OBJETIVO)))
                    filas = cur.fetchall()
                    objetivo = _comprobante_con_saldo(filas[0]) if len(filas) == 1 else None
        if fecha is not None:
            cur.execute(_PAGOS_PARECIDOS, (pid, fecha - timedelta(days=gp.DIAS_DUPLICADO), fecha + timedelta(days=gp.DIAS_DUPLICADO)))
            parecidos = [{"id": r[0], "nro": r[1], "fecha": r[2], "importe": None if r[3] is None else float(r[3])}
                         for r in cur.fetchall()]
        if con_otro:
            if fecha is not None:
                cur.execute(_OTROS_MEDIOS_DEL_PROVEEDOR, (pid, fecha - timedelta(days=DIAS_OTROS_MEDIOS),
                                                         fecha + timedelta(days=gp.DIAS_DUPLICADO_OTRO_IMPORTE),
                                                         ahora - timedelta(days=gp.DIAS_DUPLICADO_OTRO_CARGA)))
                otros_medios = [{"id": r[0], "nro": r[1], "fecha": r[2], "descripcion": r[3],
                                 "importe": None if r[4] is None else float(r[4]), "carga": r[5]} for r in cur.fetchall()]
            cur.execute("SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                        "WHERE n.nspname = 'public' AND c.relkind = 'r' AND c.relname = 'notas_creditos_compras_en_pagos'")
            if cur.fetchone() is None:
                raise ErrorEstructura("La base del programa no coincide con la receta: falta la tabla notas_creditos_compras_en_pagos.")
            cur.execute(_NC_SIN_APLICAR, (pid, list(gp.TIPOS_NOTA_DE_CREDITO), ahora - timedelta(days=gp.DIAS_NC_PENDIENTE)))
            nc_pendientes = [_comprobante_con_saldo(r) for r in cur.fetchall()]
            try:
                ref_nota = gp.referencia_de(p)
            except gc.NoCargable:
                ref_nota = None   # una referencia mal armada la rechaza el planificador
            if ref_nota is not None and ref_nota[0] == "nota_credito":
                cur.execute(_NC_YA_CARGADA, (pid, list(TIPOS_NC_REFERENCIA), ref_nota[1], ref_nota[2]))
                filas = cur.fetchall()
                if filas:
                    nc_cargada = {"id": filas[0][0], "tipo": filas[0][1], "suc": filas[0][2], "nro": filas[0][3]}
    return gp.Referencias(
        proveedor=proveedor, operario_id=operario_id, caja=caja, cuenta_bancaria=cuenta, cuenta_proveedores=cuenta_proveedores,
        cuenta_efectivo=cuenta_efectivo, siguiente_nro_pago=None if siguiente_nro is None else int(siguiente_nro),
        siguiente_grupo=siguiente_grupo, objetivo=objetivo, candidatos=candidatos, pagos_parecidos=parecidos,
        largos=dict(largos), cuenta_otro=cuenta_otro, otros_medios_recientes=otros_medios, nc_pendientes=nc_pendientes,
        nc_cargada=nc_cargada)


def escribir_pago(cur, plan: gp.Plan) -> dict:
    """Escribe el plan de una orden de pago (sin commit) y devuelve los ids creados por tabla."""
    escrito: dict = {t: [] for t in gp.TABLAS_ESCRITO}
    pago = _insertar(cur, "pagos", plan.pago)
    escrito["pagos"].append(pago)
    for m in plan.medios:
        medio = _insertar(cur, m["tabla"], m["fila"])
        vinculo = _insertar(cur, m["tabla_vinculo"], m["vinculo"], fk_id_pago=pago, **{CLAVE_DEL_MEDIO[m["medio"]]: medio})
        escrito[m["tabla"]].append(medio)
        escrito[m["tabla_vinculo"]].append(vinculo)
    asiento = _insertar(cur, "asientos_contables", plan.asiento["fila"], fk_id_pago=pago)
    escrito["asientos_contables"].append(asiento)
    for mov in plan.asiento["movimientos"]:
        escrito["asientos_contables_movimientos"].append(
            _insertar(cur, "asientos_contables_movimientos", mov, fk_id_asiento_contable=asiento))
    for imputacion in plan.imputaciones:
        escrito["pagos_en_comprobantes_compras"].append(
            _insertar(cur, "pagos_en_comprobantes_compras", imputacion, fk_id_pago=pago))
    escrito["clase"] = CLASE_PAGO
    escrito["nro_pago"] = plan.nro_pago
    return escrito


def _ids_hijos_pago(cur, pago_id: int, con_otro: bool = True) -> dict[str, list[int]]:
    """Lo que HOY cuelga de la orden de pago, con las mismas claves que `escrito` (listas ordenadas). Las tablas de otro
    medio solo se leen si el pago las usa (`con_otro`); un otro medio ajeno lo frenan igual el conteo de `verificar_pago` y
    las filas colgadas del deshacer."""
    def ids(sql: str, *params) -> list[int]:
        cur.execute(sql, params)
        return sorted(r[0] for r in cur.fetchall())

    cur.execute("""SELECT id_efectivo_medio_de_pago_en_pago, fk_id_efectivo_medio_de_pago
                   FROM efectivo_medio_de_pago_en_pagos WHERE fk_id_pago = %s""", (pago_id,))
    efectivo = cur.fetchall()
    cur.execute("""SELECT id_movimiento_cuenta_bancaria_en_pago, fk_id_movimiento_cuenta_bancaria
                   FROM movimientos_cuenta_bancaria_en_pagos WHERE fk_id_pago = %s""", (pago_id,))
    banco = cur.fetchall()
    otro = []
    if con_otro:
        cur.execute("""SELECT id_otro_medio_de_pago_en_pago, fk_id_otro_medio_de_pago
                       FROM otro_medio_de_pago_en_pagos WHERE fk_id_pago = %s""", (pago_id,))
        otro = cur.fetchall()
    asientos = ids("SELECT id_asiento_contable FROM asientos_contables WHERE fk_id_pago = %s", pago_id)
    return {
        "pagos": ids("SELECT id_pago FROM pagos WHERE id_pago = %s", pago_id),
        "efectivo_medio_de_pago": sorted(r[1] for r in efectivo),
        "efectivo_medio_de_pago_en_pagos": sorted(r[0] for r in efectivo),
        "movimientos_cuentas_bancarias": sorted(r[1] for r in banco),
        "movimientos_cuenta_bancaria_en_pagos": sorted(r[0] for r in banco),
        "otro_medio_de_pago": sorted(r[1] for r in otro),
        "otro_medio_de_pago_en_pagos": sorted(r[0] for r in otro),
        "asientos_contables": asientos,
        "asientos_contables_movimientos": ids(
            "SELECT id_asiento_contable_movimiento FROM asientos_contables_movimientos WHERE fk_id_asiento_contable = ANY(%s)",
            asientos),
        "pagos_en_comprobantes_compras": ids(
            "SELECT id_pago_en_comprobante_compra FROM pagos_en_comprobantes_compras WHERE fk_id_pago = %s", pago_id),
    }


def _esperadas_pago(plan: gp.Plan, escrito: dict) -> dict[str, dict]:
    """Las filas completas que tendrían que haber quedado (una por tabla, salvo movimientos e imputaciones)."""
    pid = escrito["pagos"][0]
    filas = {"pagos": {"id_pago": pid, **plan.pago}}
    for m in plan.medios:
        medio_id = escrito[m["tabla"]][0]
        filas[m["tabla"]] = {gp.COLUMNAS[m["tabla"]][0]: medio_id, **m["fila"]}
        filas[m["tabla_vinculo"]] = {gp.COLUMNAS[m["tabla_vinculo"]][0]: escrito[m["tabla_vinculo"]][0], "fk_id_pago": pid,
                                     CLAVE_DEL_MEDIO[m["medio"]]: medio_id, **m["vinculo"]}
    filas["asientos_contables"] = {"id_asiento_contable": escrito["asientos_contables"][0], **plan.asiento["fila"], "fk_id_pago": pid}
    return filas


def verificar_pago(cur, plan: gp.Plan, escrito: dict) -> None:
    """Relee lo escrito (misma transacción, antes del COMMIT) y comprueba que cierra: cada fila COMPLETA contra la del
    plan (con los importes en centavos), el asiento movimiento por movimiento, las imputaciones y que no haya ninguna
    otra fila colgada del pago ni un número repetido. Si no: excepción → ROLLBACK."""
    pid = escrito["pagos"][0]
    hijos = _ids_hijos_pago(cur, pid, any(m["medio"] == "otro" for m in plan.medios))
    for tabla in gp.TABLAS_ESCRITO:
        if hijos[tabla] != sorted(escrito[tabla]):
            raise AssertionError(f"Lo escrito en {tabla} no coincide con lo que quedó en la base.")
    if len(escrito["pagos_en_comprobantes_compras"]) != len(plan.imputaciones) \
            or len(escrito["asientos_contables_movimientos"]) != len(plan.asiento["movimientos"]):
        raise AssertionError("La cantidad de filas escritas no coincide con el plan.")
    usadas = {m["tabla"] for m in plan.medios}
    for tabla in ("efectivo_medio_de_pago", "movimientos_cuentas_bancarias", "otro_medio_de_pago"):
        if tabla not in usadas and hijos[tabla]:
            raise AssertionError("Quedó escrito un medio de pago que el plan no tenía.")

    for tabla, esperada in _esperadas_pago(plan, escrito).items():
        columnas = gp.COLUMNAS[tabla]
        cur.execute(f'SELECT {", ".join(columnas)} FROM public."{tabla}" WHERE {columnas[0]} = %s', (esperada[columnas[0]],))
        filas = cur.fetchall()
        if len(filas) != 1:
            raise AssertionError(f"La fila releída de {tabla} no es una sola.")
        distintas = [c for c, v in zip(columnas, filas[0]) if not _igual(esperada[c], v)]
        if distintas:
            raise AssertionError(f"La fila releída de {tabla} no coincide con el plan ({', '.join(distintas)}).")

    cur.execute("""SELECT fk_id_plan_de_cuenta, es_haber, imp_asiento_contable_movimiento, obs_asiento_contable_movimiento, es_debe
                   FROM asientos_contables_movimientos WHERE fk_id_asiento_contable = %s
                   ORDER BY id_asiento_contable_movimiento""", (escrito["asientos_contables"][0],))
    leidos = cur.fetchall()
    if any(obs != "" or debe is haber for _, haber, _, obs, debe in leidos):
        raise AssertionError("Un movimiento del asiento no es exactamente debe o haber, o trae una observación.")
    comparar_asiento(plan, [(cuenta, haber, importe) for cuenta, haber, importe, _, _ in leidos])

    columnas = gp.COLUMNAS["pagos_en_comprobantes_compras"]
    cur.execute(f'SELECT {", ".join(columnas)} FROM public."pagos_en_comprobantes_compras" WHERE fk_id_pago = %s ORDER BY 1', (pid,))
    leidas = cur.fetchall()
    esperadas = sorted(escrito["pagos_en_comprobantes_compras"])
    if [r[0] for r in leidas] != esperadas:
        raise AssertionError("Las imputaciones releídas no son las escritas.")
    for ident, fila, imputacion in zip(esperadas, leidas, plan.imputaciones):
        esperada = {"id_pago_en_comprobante_compra": ident, "fk_id_pago": pid, **imputacion}
        distintas = [c for c, v in zip(columnas, fila) if not _igual(esperada[c], v)]
        if distintas:
            raise AssertionError(f"Una imputación releída no coincide con el plan ({', '.join(distintas)}).")
    if leidas:
        cur.execute(_COMPROBANTES_POR_ID, ([r[2] for r in leidas],))
        for cid, _, _, _, _, total, imputado in cur.fetchall():
            if int(imputado) > int(total) + 1:
                raise AssertionError(f"Las imputaciones de pagos superan el total del comprobante {cid}.")

    cur.execute(_OTROS_MEDIOS_DEL_PAGO, (pid, pid, escrito["otro_medio_de_pago_en_pagos"] or [0], pid, pid))
    if cur.fetchone()[0]:
        raise AssertionError("Del pago cuelga un cheque, otro medio o una nota de crédito que el plan no tenía.")
    cur.execute("SELECT count(*) FROM pagos WHERE nro_suc_pago = %s AND nro_pago = %s", (gp.SUCURSAL, plan.nro_pago))
    if cur.fetchone()[0] != 1:
        raise AssertionError(f"El número de orden de pago {plan.nro_pago} quedó repetido (numero_ocupado).")


def _resultado_pago(plan: gp.Plan, pago_id: int) -> dict:
    """Lo que la cola recibe de una orden de pago cargada (en el plan; el id del comprobante es el que se imputó)."""
    return {"clase": CLASE_PAGO, "pago_id": pago_id, "nro_suc_pago": gp.SUCURSAL, "nro_pago": plan.nro_pago,
            "imputaciones": [{"comprobante_id": i["fk_id_comprobante_compra"], "importe": i["imp_pago_en_comprobante_compra"]}
                             for i in plan.imputaciones],
            "a_favor": plan.a_favor, "duplicado_de": plan.duplicado_de}


# ------------------------------------------------------------------ diario local

def _base_de(cfg: dict[str, str], base: str | None) -> str:
    return base or cfg.get("GARRO_BASE", "")


def diario_escribir(evento: str, carga: dict, base: str, **datos) -> None:
    """Una línea JSON por evento. Nunca guarda la propuesta: solo clave, total y los ids escritos."""
    linea = {"hora": datetime.now().isoformat(timespec="seconds"), "carga": carga.get("id"),
             "clave": carga.get("clave"), "base": base, "evento": evento, **datos}
    with open(DIARIO, "a", encoding="utf-8") as f:
        f.write(json.dumps(linea, ensure_ascii=False, default=str) + "\n")
        f.flush()
        os.fsync(f.fileno())


def diario_ultimo(carga_id, eventos: tuple[str, ...], base: str) -> dict | None:
    """Último evento del diario (de los pedidos) de esa carga en ESA base, o None."""
    ultimo = None
    try:
        with open(DIARIO, encoding="utf-8") as f:
            for linea in f:
                try:
                    d = json.loads(linea)
                except ValueError:
                    continue
                if (isinstance(d, dict) and d.get("carga") == carga_id and d.get("base") == base
                        and d.get("evento") in eventos):
                    ultimo = d
    except OSError:
        return None
    return ultimo


# ------------------------------------------------------------------ cargar una

MOTIVO_CONEXION = "No se pudo conectar con Gestión Integral o se cortó la conexión; el detalle está en el log local."
MOTIVO_OCUPADO = "Gestión Integral estaba ocupado (tablas bloqueadas o consulta demasiado lenta); se reintenta."


def _es_de_conexion(e: BaseException) -> bool:
    try:
        import psycopg2
    except ImportError:
        return isinstance(e, g.ErrorSync)
    return isinstance(e, (g.ErrorSync, psycopg2.OperationalError, psycopg2.InterfaceError))


def _resultado_de_excepcion(e: BaseException) -> dict:
    """Una excepción ANTES del COMMIT (ya hecho el ROLLBACK, nada quedó escrito) como resultado para la cola.
    Lo transitorio vuelve a la cola (`pendiente`); lo demás es un error. El texto de un error de conexión
    nunca sale de la PC (puede traer el host): el detalle queda en el log local."""
    pgcode = getattr(e, "pgcode", None)
    if pgcode in ("55P03", "57014"):  # lock_timeout / statement_timeout
        return {"estado": "pendiente", "codigo": "ocupado", "motivo": MOTIVO_OCUPADO}
    if _es_de_conexion(e):
        return {"estado": "pendiente", "codigo": "sin_conexion", "motivo": MOTIVO_CONEXION}
    return {"estado": "error", "codigo": "excepcion", "motivo": _corto(e)}


def _buscar_lo_propio(cfg: dict[str, str], propuesta: dict, base: str | None) -> tuple[int | None, bool]:
    """Para una retomada: ¿el bot ya escribió este comprobante? Consulta mínima, de solo lectura y sin LOCK, que no
    depende de ninguna guarda. Devuelve (id o None, conclusiva): `conclusiva` es False si no se pudo saber."""
    con = conectar_garro(cfg, solo_lectura=True, base=base)
    try:
        cur = con.cursor()
        cur.execute("SELECT id_operario FROM operarios WHERE nombre_usuario = %s AND habilitado",
                    (cfg.get("CARGAS_OPERARIO", OPERARIO_POR_DEFECTO),))
        operarios = cur.fetchall()
        cur.execute("SELECT id_proveedor, cuit_proveedor, raz_soc_proveedor, nom_fan_proveedor, es_activo FROM proveedores")
        todos = [{"id": r[0], "cuit": r[1], "razon_social": r[2], "fantasia": r[3], "activo": r[4]} for r in cur.fetchall()]
        proveedores = gc.proveedores_de(propuesta, todos)
        numero = gc._entero(propuesta.get("numero"))
        if len(operarios) != 1 or len(proveedores) != 1 or numero is None:
            return None, False
        cur.execute("""SELECT id_comprobante_compra FROM comprobantes_compras
                       WHERE estado_comprobante_compra = 'activo' AND fk_id_proveedor = %s
                         AND nro_comprobante_compra = %s AND fk_id_operario = %s ORDER BY 1""",
                    (proveedores[0]["id"], numero, operarios[0][0]))
        filas = cur.fetchall()
        if len(filas) > 1:
            return None, False
        return (filas[0][0] if filas else None), True
    finally:
        con.close()


def _buscar_lo_propio_numerado(cfg: dict[str, str], carga: dict, propuesta: dict, base: str | None,
                               nombre_base: str) -> tuple[int | None, bool, dict]:
    """Retomada de un Remito X que pidió numeración automática (la propuesta no trae número). Devuelve
    (id o None, conclusiva, extra): extra trae `problema` («varios» o «huella») y `motivo`, o el punto de venta y el número
    del que se encontró.
    Primero el número que el diario local alcanzó a anotar (evento «cargada» o «intento»): proveedor + número + usuario
    del bot. Sin eso, proveedor + Remito X + usuario del bot + fecha + total (en centavos). Un único resultado es «ya
    cargada» (si el diario guardó la huella, tiene que coincidir); ninguno, se puede volver a cargar; más de uno, a revisar."""
    fecha = _fecha_de(propuesta)
    total = gc._numero(carga.get("payload", {}).get("total_pesos") if isinstance(carga.get("payload"), dict) else None)
    previo = diario_ultimo(carga.get("id"), ("cargada",), nombre_base)
    anotado = previo or diario_ultimo(carga.get("id"), ("intento",), nombre_base) or {}
    num = anotado.get("escrito", {}).get("numeracion") if isinstance(anotado.get("escrito"), dict) else anotado.get("numeracion")
    num = num if isinstance(num, dict) and gc._entero(num.get("numero")) else None
    if num is None and (fecha is None or total is None):
        return None, False, {}
    con = conectar_garro(cfg, solo_lectura=True, base=base)
    try:
        cur = con.cursor()
        cur.execute("SELECT id_operario FROM operarios WHERE nombre_usuario = %s AND habilitado",
                    (cfg.get("CARGAS_OPERARIO", OPERARIO_POR_DEFECTO),))
        operarios = cur.fetchall()
        cur.execute("SELECT id_proveedor, cuit_proveedor, raz_soc_proveedor, nom_fan_proveedor, es_activo FROM proveedores")
        todos = [{"id": r[0], "cuit": r[1], "razon_social": r[2], "fantasia": r[3], "activo": r[4]} for r in cur.fetchall()]
        proveedores = gc.proveedores_de(propuesta, todos)
        if len(operarios) != 1 or len(proveedores) != 1:
            return None, False, {}
        prov, operario = proveedores[0]["id"], operarios[0][0]
        if num is not None:
            cur.execute("""SELECT id_comprobante_compra, nro_suc_comprobante_compra, nro_comprobante_compra FROM comprobantes_compras AS c
                           WHERE estado_comprobante_compra = 'activo' AND fk_id_proveedor = %s AND fk_id_tipo_comprobante_compra = %s
                             AND nro_comprobante_compra = %s AND fk_id_operario = %s ORDER BY 1""",
                        (prov, gc.TIPO_REMITO_X, gc._entero(num["numero"]), operario))
            encontrados = [{"id": r[0], "punto_venta": r[1], "numero": r[2]} for r in cur.fetchall()]
        else:
            encontrados = [{"id": r["id"], "punto_venta": r["punto_venta"], "numero": r["numero"]}
                           for r in remitos_del_dia(cur, prov, fecha, operario) if abs(r["centavos"] - round(total * 100)) <= 1]
        if len(encontrados) > 1:
            ids = ", ".join(str(e["id"]) for e in encontrados)
            return None, True, {"problema": "varios", "motivo": (
                f"Esta carga (Remito X numerado automáticamente) se cortó sin saber si se escribió, y hay más de un comprobante del bot "
                f"que podría ser el suyo (ids {ids}): lo revisa una persona.")}
        if not encontrados:
            return None, True, {}
        e = encontrados[0]
        escrito = previo.get("escrito") if previo else None
        if isinstance(escrito, dict) and escrito.get("huella"):
            try:
                normal = _normalizar_escrito(escrito)
                if huella(cur, normal) != normal["huella"]:
                    return e["id"], True, {"problema": "huella", "motivo": (
                        f"El comprobante {e['id']} es el de esta carga, pero alguien lo modificó en el programa después de cargarlo "
                        "(la huella no coincide): lo revisa una persona.")}
            except ErrorDeshacer:
                return e["id"], True, {"problema": "huella", "motivo": "El diario local de esta carga no es válido: lo revisa una persona."}
        return e["id"], True, {"punto_venta": e["punto_venta"], "numero": e["numero"]}
    finally:
        con.close()


def _buscar_movimiento_propio(cfg: dict[str, str], propuesta: dict, base: str | None) -> tuple[int | None, bool]:
    """Para una retomada: ¿el bot ya escribió este movimiento? Mismo usuario del bot, mismo tipo, misma descripción
    exacta, misma fecha y el mismo importe en centavos (sumando sus medios). Solo lectura y sin LOCK. Devuelve
    (id o None, conclusiva): `conclusiva` es False si no se pudo saber."""
    tipo_id = gc._entero(propuesta.get("tipo_mov_id"))
    descripcion = gc.limpiar_texto(propuesta.get("descripcion")) if isinstance(propuesta.get("descripcion"), str) else ""
    importe = gm._importe_valido(propuesta.get("importe"))
    fecha = propuesta.get("fecha")
    try:
        fecha = date.fromisoformat(fecha) if isinstance(fecha, str) else None
    except ValueError:
        fecha = None
    if tipo_id is None or not descripcion or importe is None or fecha is None:
        return None, False
    con = conectar_garro(cfg, solo_lectura=True, base=base)
    try:
        cur = con.cursor()
        cur.execute("SELECT id_operario FROM operarios WHERE nombre_usuario = %s AND habilitado",
                    (cfg.get("CARGAS_OPERARIO", OPERARIO_POR_DEFECTO),))
        operarios = cur.fetchall()
        if len(operarios) != 1:
            return None, False
        cur.execute(f"""SELECT m.id_movimiento_fondo FROM movimientos_fondos AS m
                        WHERE m.fk_id_operario = %s AND m.fk_id_movimiento_fondo_tipo = %s AND m.des_movimiento_fondo = %s
                          AND m.fec_movimiento_fondo::date = %s AND round(({_IMPORTE_DEL_MOVIMIENTO}) * 100) = %s
                        ORDER BY 1""", (operarios[0][0], tipo_id, descripcion, fecha, _centavos(importe)))
        filas = cur.fetchall()
        if len(filas) > 1:
            return None, False
        return (filas[0][0] if filas else None), True
    finally:
        con.close()


def _pagos_de_otras_cargas(carga_id, nombre_base: str) -> set[int]:
    """Ids de pagos que el diario local da por escritos por OTRA carga de esa base: nunca se toman por propios."""
    ajenos: set[int] = set()
    try:
        with open(DIARIO, encoding="utf-8") as f:
            for linea in f:
                try:
                    d = json.loads(linea)
                except ValueError:
                    continue
                if isinstance(d, dict) and d.get("base") == nombre_base and d.get("evento") == "cargada" \
                        and d.get("carga") != carga_id and isinstance(d.get("escrito"), dict):
                    ajenos.update(x for x in d["escrito"].get("pagos", []) if isinstance(x, int))
    except OSError:
        pass
    return ajenos


def _buscar_pago_propio(cfg: dict[str, str], carga: dict, propuesta: dict, base: str | None,
                        nombre_base: str) -> tuple[int | None, bool, dict]:
    """Retomada de una orden de pago que se cortó sin saber si se escribió. Devuelve (id o None, conclusiva, extra);
    `extra` trae `problema` («varios» o «huella») y `motivo`, o el número y lo imputado del que se encontró.
    Primero el número de orden que el diario local alcanzó a anotar (evento «cargada» o «intento»): proveedor + usuario
    del bot + sucursal 1 + ese número. Sin eso: proveedor + usuario del bot + fecha + total de los medios (en centavos),
    sin contar los pagos que el diario da por escritos por otra carga. Un único resultado es «ya cargada» (si el diario
    guardó la huella, tiene que coincidir); ninguno, se puede volver a cargar; más de uno, a revisar."""
    payload = carga.get("payload") if isinstance(carga.get("payload"), dict) else {}
    pid = gc.proveedor_garro_id(propuesta)
    fecha = _fecha_de(propuesta)
    total = gc._numero(payload.get("total_pesos"))
    previo = diario_ultimo(carga.get("id"), ("cargada",), nombre_base)
    anotado = previo or diario_ultimo(carga.get("id"), ("intento",), nombre_base) or {}
    nro = anotado.get("nro_pago") if "nro_pago" in anotado else (anotado.get("escrito") or {}).get("nro_pago")
    nro = gc._entero(nro)
    if pid is None or (nro is None and (fecha is None or total is None)):
        return None, False, {}
    con = conectar_garro(cfg, solo_lectura=True, base=base)
    try:
        cur = con.cursor()
        cur.execute("SELECT id_operario FROM operarios WHERE nombre_usuario = %s AND habilitado",
                    (cfg.get("CARGAS_OPERARIO", OPERARIO_POR_DEFECTO),))
        operarios = cur.fetchall()
        if len(operarios) != 1:
            return None, False, {}
        base_sql = "SELECT p.id_pago, p.nro_pago FROM pagos AS p WHERE p.fk_id_proveedor = %s AND p.fk_id_operario = %s AND p.nro_suc_pago = %s"
        if nro is not None:
            cur.execute(base_sql + " AND p.nro_pago = %s ORDER BY 1", (pid, operarios[0][0], gp.SUCURSAL, nro))
        else:
            cur.execute(base_sql + f""" AND p.fec_pago::date = %s AND (SELECT round(sum(m.imp) * 100)
                                          FROM ({_MEDIOS_DE_PAGO}) AS m WHERE m.pago = p.id_pago) = %s ORDER BY 1""",
                        (pid, operarios[0][0], gp.SUCURSAL, fecha, _centavos(total)))
        ajenos = _pagos_de_otras_cargas(carga.get("id"), nombre_base)
        encontrados = [{"id": r[0], "nro": r[1]} for r in cur.fetchall() if r[0] not in ajenos]
        if len(encontrados) > 1:
            ids = ", ".join(str(e["id"]) for e in encontrados)
            return None, True, {"problema": "varios", "motivo": (
                f"Esta orden de pago se cortó sin saber si se escribió, y hay más de un pago del bot que podría ser el suyo "
                f"(ids {ids}): lo revisa una persona.")}
        if not encontrados:
            return None, True, {}
        e = encontrados[0]
        escrito = previo.get("escrito") if previo else None
        if isinstance(escrito, dict) and escrito.get("huella"):
            try:
                normal = _normalizar_escrito(escrito)
                if huella(cur, normal, gp.TABLAS_ESCRITO) != normal["huella"]:
                    return e["id"], True, {"problema": "huella", "motivo": (
                        f"El pago {e['id']} es el de esta carga, pero alguien lo modificó en el programa después de cargarlo "
                        "(la huella no coincide): lo revisa una persona.")}
            except ErrorDeshacer:
                return e["id"], True, {"problema": "huella", "motivo": "El diario local de esta carga no es válido: lo revisa una persona."}
        cur.execute("SELECT fk_id_comprobante_compra, imp_pago_en_comprobante_compra FROM pagos_en_comprobantes_compras "
                    "WHERE fk_id_pago = %s ORDER BY 1", (e["id"],))
        imputaciones = [{"comprobante_id": r[0], "importe": gc.r2(float(r[1]))} for r in cur.fetchall()]
        a_favor = None if total is None else gc.r2(total - sum(i["importe"] for i in imputaciones))
        return e["id"], True, {"nro_suc_pago": gp.SUCURSAL, "nro_pago": e["nro"], "imputaciones": imputaciones, "a_favor": a_favor}
    finally:
        con.close()


def _estado_de_dependencia(dep: dict) -> str:
    """El estado de la compra de la que depende un pago, como lo entiende el planificador. Una compra «cargada» solo vale
    si se cargó en real; cualquier combinación rara (o sin modo) frena el pago."""
    estado = dep.get("estado")
    if estado == "cargada":
        return "cargada" if dep.get("modo") == "real" else "inconsistente"
    return estado if isinstance(estado, str) else "desconocido"


def _incierta(resultado: dict, retomada: bool) -> dict:
    """En una retomada, lo que no sea «escrita ahora» ni un rechazo posterior a una búsqueda concluyente no se
    resuelve: no se sabe si quedó algo escrito."""
    if retomada and resultado["estado"] in ("error", "pendiente"):
        return {**resultado, "estado": "indeterminado"}
    return resultado


def cargar_una(cfg: dict[str, str], carga: dict, en_seco: bool, ahora: datetime | None = None,
               base: str | None = None) -> dict:
    """Planifica y, si no es en seco, escribe UN comprobante. Devuelve el resultado para la cola:
    simulada / cargada / rechazada / error / pendiente (vuelve a la cola: se sabe que no se escribió nada).
    «indeterminado» significa que no se pudo saber si quedó algo escrito: la carga no se resuelve y la próxima
    pasada la recibe como retomada."""
    ahora = ahora or datetime.now()
    payload = carga.get("payload") if isinstance(carga.get("payload"), dict) else {}
    propuesta = payload.get("propuesta") if isinstance(payload.get("propuesta"), dict) else {}
    nombre_base = _base_de(cfg, base)
    clase_propuesta, clase_cola = propuesta.get("clase"), carga.get("clase")
    clase = clase_propuesta or clase_cola or CLASE_COMPRA
    if clase == CLASE_COTIZACION and clase_cola in (None, CLASE_COTIZACION):
        return cargar_cotizacion(cfg, carga, propuesta, en_seco, ahora, base)
    if clase not in CLASES_DE_LA_COLA or (clase_propuesta and clase_cola and clase_propuesta != clase_cola):
        return {"estado": "rechazada", "codigo": "clase",
                "motivo": "La clase de la carga no es una de las que se cargan, o no coincide entre la cola y la propuesta."}
    movimiento, pago = clase == CLASE_MOVIMIENTO, clase == CLASE_PAGO
    dep = dependencia_de(carga, payload) if pago else None
    aviso_virtual = None
    if dep is not None and dep.get("estado") == "simulada" and not en_seco:
        # La compra de la que depende solo se simuló: el pago se simula contra el plan de esa compra, nunca se escribe.
        en_seco, aviso_virtual = True, "la compra de la que depende el pago solo se simuló: el pago se simuló contra su plan"
    # Una retomada de una carga real puede haber escrito antes de cortarse: LO PRIMERO es buscar lo propio,
    # aunque ahora la escritura esté apagada en esta instalación (si no, quedaría como rechazada por «ya cargado»
    # algo que cargó el bot). Una carga en seco nunca escribió nada: no busca y se simula normal.
    retomada_real = bool(carga.get("retomada")) and carga.get("modo") == "real"
    retomada = retomada_real and not en_seco

    # Un movimiento solo se toma por propio si ESTA carga dejó un «intento» en el diario de esta base: sin intento nunca
    # empezó a escribir y se planifica como una carga nueva.
    intento = diario_ultimo(carga.get("id"), ("intento",), nombre_base) if movimiento else True
    if retomada_real and intento:
        try:
            if pago:
                existente, conclusiva, extra_busqueda = _buscar_pago_propio(cfg, carga, propuesta, base, nombre_base)
            elif not movimiento and propuesta.get("numerar") is not None:
                existente, conclusiva, extra_busqueda = _buscar_lo_propio_numerado(cfg, carga, propuesta, base, nombre_base)
            else:
                existente, conclusiva = (_buscar_movimiento_propio if movimiento else _buscar_lo_propio)(cfg, propuesta, base)
                extra_busqueda = {}
        except Exception as e:
            g.escribir_traza()
            g.decir(f"{_ahora_txt()} (cargas) carga {carga.get('id')}: no se pudo buscar lo ya escrito: {_corto(e)}")
            return {"estado": "indeterminado", "codigo": "busqueda_fallida",
                    "motivo": "No se pudo comprobar si la carga ya estaba escrita; el detalle está en el log local."}
        clave_id = "pago_id" if pago else "comprobante_id"
        if extra_busqueda.get("problema"):
            return {"estado": "revisar", "codigo": "varios_propios" if extra_busqueda["problema"] == "varios" else "huella_distinta",
                    "motivo": extra_busqueda["motivo"], **({clave_id: existente} if existente is not None else {})}
        if existente is not None:
            previo = diario_ultimo(carga.get("id"), ("cargada",), nombre_base)
            if pago:
                id_propio = {"clase": CLASE_PAGO, "pago_id": existente}
            else:
                id_propio = {"clase": CLASE_MOVIMIENTO, "movimiento_id": existente} if movimiento else {"comprobante_id": existente}
            return {"estado": "cargada", **id_propio, "recuperada": True,
                    "escrito": previo.get("escrito") if previo else None,
                    **({k: extra_busqueda[k] for k in ("punto_venta", "numero", "nro_suc_pago", "nro_pago", "imputaciones", "a_favor")
                        if k in extra_busqueda})}
        if not conclusiva:
            return {"estado": "indeterminado", "codigo": "busqueda_inconclusa",
                    "motivo": "No se pudo comprobar si la carga ya estaba escrita (usuario del bot, proveedor o descripción no únicos)."}
        cierre = (diario_ultimo(carga.get("id"), ("cargada", "deshecha"), nombre_base) or {}).get("evento")
        if (movimiento or (pago and diario_ultimo(carga.get("id"), ("intento",), nombre_base))) and cierre is None:
            # Hubo un intento, no consta que se haya confirmado ni deshecho y ahora no se encuentra nada: no se sabe si
            # el COMMIT se hizo y alguien lo borró, o si no llegó. No se replanifica.
            return {"estado": "indeterminado", "codigo": "intento_sin_resultado",
                    "motivo": "El diario local tiene un intento de esta carga sin resultado y no se encuentra nada en el programa."}
        if cierre == "cargada":
            # El diario dice que esta carga SÍ se escribió y ahora no está: alguien la anuló en el programa.
            # No se vuelve a escribir algo que una persona decidió borrar: queda para revisar.
            return {"estado": "indeterminado", "codigo": "escrita_y_ya_no_esta",
                    "motivo": "La carga figura como escrita en el diario local y ya no está en el programa."}

    con = None
    en_commit = False
    try:
        con = conectar_garro(cfg, solo_lectura=en_seco, base=base)
        cur = con.cursor()
        if pago:
            largos = verificar_estructura(cur, *gp.estructura_de(lleva_otro(propuesta)))
            if not en_seco:
                cur.execute(LOCK_TABLAS_PAGO)
            ref_pago = leer_referencias_pago(cur, propuesta, ahora, cfg, largos, dep)
            plan_pago = gp.planificar(propuesta, ref_pago, ahora, payload.get("total_pesos"),
                                      dependencia=None if dep is None else {"estado": _estado_de_dependencia(dep)})
            resumen, importe = plan_pago.resumen(), plan_pago.importe
        elif movimiento:
            largos = verificar_estructura(cur, gm.COLUMNAS, gm.TIPOS)
            if not en_seco:
                cur.execute(LOCK_TABLAS_MOVIMIENTO)
            ref_mov = leer_referencias_movimiento(cur, propuesta, ahora, cfg, largos)
            plan_mov = gm.planificar(propuesta, ref_mov, ahora, payload.get("total_pesos"))
            resumen, importe = plan_mov.resumen(), plan_mov.importe
        else:
            largos = verificar_estructura(cur)
            if not en_seco:
                # Con las tablas bloqueadas, ni los duplicados, ni los restos de los pagos ni el número de asiento
                # cambian hasta el COMMIT.
                cur.execute(LOCK_TABLAS)
            ref = leer_referencias(cur, propuesta, ahora, cfg, largos)
            plan = gc.planificar(payload, ref, ahora)
            resumen, importe = plan.resumen(), plan.total
        numeracion = resumen.get("numeracion") if not (movimiento or pago) else None
        if en_seco:
            con.rollback()
            if numeracion:
                resumen["numeracion"] = {**numeracion, "nota": "a confirmar al cargar"}
            return {"estado": "simulada", "plan": resumen, **({"aviso": aviso_virtual} if aviso_virtual else {}),
                    **({"simulado": True, "nro_pago_propuesto": plan_pago.nro_pago} if pago else {})}

        try:
            diario_escribir("intento", carga, nombre_base, total=gc.r2(importe),
                            **({"numeracion": {"punto_venta": numeracion["punto_venta"], "numero": numeracion["numero"]}} if numeracion else {}),
                            **({"nro_pago": plan_pago.nro_pago} if pago else {}))
        except OSError as e:
            raise ErrorDiario(f"No se pudo anotar en el diario local: {e}") from e
        if pago:
            escrito = escribir_pago(cur, plan_pago)
            verificar_pago(cur, plan_pago, escrito)
            escrito["huella"] = huella(cur, escrito, gp.TABLAS_ESCRITO)
            identificador = _resultado_pago(plan_pago, escrito["pagos"][0])
        elif movimiento:
            escrito = escribir_movimiento(cur, plan_mov)
            verificar_movimiento(cur, plan_mov, escrito)
            escrito["huella"] = huella(cur, escrito, gm.TABLAS_ESCRITO)
            identificador = {"clase": CLASE_MOVIMIENTO, "movimiento_id": escrito["movimientos_fondos"][0]}
        else:
            escrito = escribir(cur, plan)
            verificar_escrito(cur, plan, escrito)
            escrito["huella"] = huella(cur, escrito)  # incluye el punto de venta y el número realmente escritos
            identificador = {"comprobante_id": escrito["comprobantes_compras"][0]}
            if numeracion:
                escrito["numeracion"] = {"punto_venta": numeracion["punto_venta"], "numero": numeracion["numero"]}
                identificador = {**identificador, "punto_venta": numeracion["punto_venta"], "numero": numeracion["numero"]}
        en_commit = True
        con.commit()
        en_commit = False
        try:
            diario_escribir("cargada", carga, nombre_base, escrito=escrito)
        except OSError:
            g.escribir_traza()
            g.decir(f"{_ahora_txt()} (cargas) AVISO: no se pudo anotar en el diario local la carga {carga.get('id')}.")
        return {"estado": "cargada", **identificador, "escrito": escrito, "plan": resumen}
    except gc.NoCargable as e:
        _rollback(con)
        detalle = getattr(e, "detalle", None)
        return {"estado": "rechazada", "codigo": e.codigo, "motivo": e.mensaje, **({"detalle": detalle} if detalle else {})}
    except ErrorEstructura as e:
        _rollback(con)
        return _incierta({"estado": "error", "codigo": "estructura", "motivo": str(e)[:500]}, retomada)
    except Exception as e:
        g.escribir_traza()
        g.decir(f"{_ahora_txt()} (cargas) carga {carga.get('id')}: {_corto(e)}")
        if en_commit:
            return {"estado": "indeterminado", "codigo": "commit_incierto",
                    "motivo": "No se pudo confirmar si el COMMIT se hizo; el detalle está en el log local."}
        _rollback(con)
        return _incierta(_resultado_de_excepcion(e), retomada)
    finally:
        if con is not None:
            try:
                con.close()
            except Exception:
                pass


def _rollback(con) -> None:
    if con is not None:
        try:
            con.rollback()
        except Exception:
            pass


# ------------------------------------------------------------------ cola en Supabase

def _destino(cfg: dict[str, str], sql: str, params: tuple = ()):
    """Una llamada corta a Supabase en su propia conexión y transacción."""
    con = g.conectar_destino(cfg)
    try:
        with con.cursor() as cur:
            cur.execute(sql, params)
            fila = cur.fetchone()
        con.commit()
        return fila[0] if fila else None
    except Exception as e:
        if getattr(e, "pgcode", None) in ("42883", "3F000"):  # función o schema inexistente
            raise ColaSinFunciones() from e
        raise
    finally:
        con.close()


def _clases_sql(clases: tuple[str, ...]) -> str:
    return "SELECT garro.cargas_tomar(ARRAY[" + ",".join(f"'{c}'" for c in clases) + "])"


def cola_tomar(cfg: dict[str, str]) -> dict | None:
    """Toma la próxima carga de las clases que esta versión sabe escribir (compras, movimientos de fondos y órdenes de
    pago). Un servidor que no conoce una clase contesta 22023: se vuelve a pedir con las dos de siempre; uno sin la
    función con clases (42883), con la versión sin argumentos."""
    try:
        return _destino(cfg, _clases_sql(CLASES_DE_LA_COLA))
    except ColaSinFunciones:
        # La cola todavía no tiene la versión con clases (migración pendiente): las compras siguen como siempre.
        return _destino(cfg, "SELECT garro.cargas_tomar()")
    except Exception as e:
        if getattr(e, "pgcode", None) != "22023":
            raise
    # La cola no conoce la clase `pago` (todavía no tiene su migración): sigue con compras y movimientos.
    try:
        return _destino(cfg, _clases_sql(CLASES_SIN_PAGO))
    except ColaSinFunciones:
        return _destino(cfg, "SELECT garro.cargas_tomar()")


def cola_resolver(cfg: dict[str, str], carga_id: int, estado: str, resultado: dict) -> None:
    """Resuelve la carga en la cola. La función devuelve true si la transición es válida: cualquier otra cosa
    (false, NULL) es un error y la carga NO queda resuelta."""
    ok = _destino(cfg, "SELECT garro.cargas_resolver(%s, %s, %s::jsonb)",
                  (carga_id, estado, json.dumps(resultado, ensure_ascii=False, default=str)))
    if ok is not True:
        raise ErrorCola(f"La cola no aceptó pasar la carga {carga_id} a «{estado}».")


def cola_leer(cfg: dict[str, str], carga_id: int) -> dict | None:
    return _destino(cfg, "SELECT garro.cargas_leer(%s)", (carga_id,))


# ------------------------------------------------------------------ candado y pasada

def tomar_lock(ruta: str):
    """Candado del sistema operativo sobre un archivo abierto durante toda la pasada (mismo patrón que el
    relevamiento): si el proceso muere, el sistema lo suelta solo. Devuelve el archivo o None si está tomado."""
    f = open(ruta, "a+b")
    try:
        if sys.platform == "win32":
            import msvcrt
            f.seek(0, os.SEEK_END)
            if f.tell() == 0:
                f.write(b"0")
                f.flush()
            f.seek(0)
            pedir = lambda: msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)  # noqa: E731
            ocupado = (errno.EACCES, errno.EDEADLK, 36)
        else:
            import fcntl
            pedir = lambda: fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)  # noqa: E731
            ocupado = (errno.EAGAIN, errno.EWOULDBLOCK, errno.EACCES)
        try:
            pedir()
        except OSError as e:
            if e.errno in ocupado:
                f.close()
                return None
            raise
    except BaseException:
        f.close()
        raise
    return f


def soltar_lock(f) -> None:
    try:
        if sys.platform == "win32":
            import msvcrt
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(f.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass
    finally:
        f.close()


def _cargas_por_pasada(cfg: dict[str, str]) -> int:
    try:
        n = int(cfg.get("CARGAS_POR_PASADA", "").strip() or POR_PASADA_DEFECTO)
    except ValueError:
        n = POR_PASADA_DEFECTO
    return max(1, min(n, POR_PASADA_MAXIMO))


def _linea_de_log(carga_id, resultado: dict) -> str:
    codigo = f" ({resultado['codigo']})" if resultado.get("codigo") else ""
    extra = " [recuperada]" if resultado.get("recuperada") else ""
    return f"{_ahora_txt()} (cargas) carga {carga_id}: {resultado['estado']}{codigo}{extra}"


def pasada(cfg: dict[str, str]) -> str:
    """Procesa hasta CARGAS_POR_PASADA cargas de la cola. Apagada salvo CARGAS=1. Una sola pasada a la vez.

    Devuelve "seguir" si terminó limpia (cola vacía o tope de la pasada) y "cortar" si no conviene volver a mirar la cola
    en esta corrida (apagada, otra pasada en curso, sin funciones en Supabase, una carga indeterminada, devuelta a la
    cola o sin poder resolverse): garro_sync.cargas_espera solo vuelve a mirar con "seguir"."""
    if cfg.get("CARGAS", "0").strip() != "1":
        return "cortar"
    lock = tomar_lock(ARCHIVO_LOCK)
    if lock is None:
        return "cortar"
    try:
        real_permitido = cfg.get("CARGAS_REAL", "0").strip() == "1"
        for _ in range(_cargas_por_pasada(cfg)):
            try:
                carga = cola_tomar(cfg)
            except ColaSinFunciones:
                g.decir(f"{_ahora_txt()} (cargas) Supabase todavía no tiene la cola de cargas; no se hace nada.")
                return "cortar"
            if not carga:
                return "seguir"
            es_real = carga.get("modo") == "real"
            en_seco = not (es_real and real_permitido)
            resultado = cargar_una(cfg, carga, en_seco=en_seco)
            if es_real and en_seco and resultado.get("estado") == "simulada":
                resultado.setdefault("aviso", "la escritura real está apagada en esta instalación")
            g.decir(_linea_de_log(carga.get("id"), resultado))
            if resultado["estado"] == "indeterminado":
                return "cortar"  # sin resolver: la próxima pasada la recibe como retomada y busca si quedó escrita
            try:
                cola_resolver(cfg, carga["id"], resultado["estado"], resultado)
            except Exception as e:
                # Si ya se escribió en Garro NO se reintenta escribir: la próxima pasada la recupera como retomada.
                g.escribir_traza(limitar=True)
                g.decir(f"{_ahora_txt()} (cargas) ERROR al resolver la carga {carga.get('id')} en Supabase: {_corto(e)}")
                return "cortar"
            if resultado["estado"] == "pendiente":
                return "cortar"  # volvió a la cola: no se la vuelve a tomar en esta misma corrida
        return "seguir"
    finally:
        soltar_lock(lock)


# ------------------------------------------------------------------ deshacer

# Columnas de otras tablas que apuntan a lo que escribimos: qué ids de nuestras tablas apuntan.
COLUMNAS_QUE_APUNTAN = {
    "fk_id_comprobante_compra": "comprobantes_compras",
    "fk_id_item_comprobante_compra": "items_comprobantes_compras",
    "fk_id_asiento_contable": "asientos_contables",
    "fk_id_concepto_compra": "conceptos_compras",
}
COLUMNAS_QUE_APUNTAN_COTIZACION = {
    "fk_id_presupuesto": "presupuestos",
    "fk_id_item_presupuesto": "items_presupuesto",
    "fk_id_concepto_presupuesto": "conceptos_presupuestos",
}


def _escrito_de_la_carga(cfg: dict[str, str], carga_id, copia: str | None) -> dict:
    """`escrito` de una carga ya cargada. En la base real manda la cola (tiene que responder y decir «cargada»;
    sin diario de reemplazo). En una copia nunca se toca la cola: se usa el diario, solo las entradas de esa base.
    Una cotización habilitada en real (`real-...`) tampoco pasó por la cola: también manda el diario."""
    if copia is not None or _es_carga_real(carga_id):
        base = _base_de(cfg, copia)
        ultimo = diario_ultimo(carga_id, ("cargada", "deshecha"), base)
        if ultimo is None:
            raise ErrorDeshacer("sin_escrito", f"No hay registro de la carga {carga_id} en la base {base}.")
        if ultimo["evento"] == "deshecha":
            raise ErrorDeshacer("ya_deshecha", f"La carga {carga_id} ya está deshecha.")
        if not isinstance(ultimo.get("escrito"), dict):
            raise ErrorDeshacer("sin_escrito", f"El diario no tiene lo escrito por la carga {carga_id}.")
        return ultimo["escrito"]
    try:
        fila = cola_leer(cfg, carga_id)
    except Exception as e:
        g.escribir_traza()
        g.decir(f"{_ahora_txt()} (cargas) deshacer: la cola no respondió: {_corto(e)}")
        raise ErrorDeshacer("cola_no_responde", "La cola de Supabase no respondió: no se deshace nada "
                                                "sin saber en qué estado está la carga.") from None
    if not isinstance(fila, dict):
        raise ErrorDeshacer("sin_carga", f"No existe la carga {carga_id} en la cola.")
    if fila.get("estado") == "deshecha":
        raise ErrorDeshacer("ya_deshecha", f"La carga {carga_id} ya está deshecha.")
    if fila.get("estado") != "cargada":
        raise ErrorDeshacer("no_cargada", f"La carga {carga_id} no está cargada (estado: {fila.get('estado')}).")
    resultado = fila.get("resultado")
    if isinstance(resultado, dict) and isinstance(resultado.get("escrito"), dict):
        return resultado["escrito"]
    ultimo = diario_ultimo(carga_id, ("cargada", "deshecha"), _base_de(cfg, None))
    if ultimo and ultimo["evento"] == "cargada" and isinstance(ultimo.get("escrito"), dict):
        return ultimo["escrito"]
    raise ErrorDeshacer("sin_escrito", f"No hay registro de qué se escribió para la carga {carga_id}.")


def _normalizar_escrito(escrito: dict) -> dict:
    clase = escrito.get("clase", CLASE_COMPRA)
    if clase not in CLASES_DE_LA_COLA + (CLASE_COTIZACION,):
        raise ErrorDeshacer("escrito_invalido", "El registro de lo escrito es de una clase desconocida.")
    tablas = {CLASE_MOVIMIENTO: gm.TABLAS_ESCRITO, CLASE_PAGO: gp.TABLAS_ESCRITO, CLASE_COTIZACION: gct.TABLAS_ESCRITO}.get(clase, TABLAS_ESCRITO)
    salida: dict = {"clase": clase}
    for tabla in tablas:
        lista = escrito.get(tabla, [])
        if not isinstance(lista, list) or not all(isinstance(x, int) and not isinstance(x, bool) for x in lista):
            raise ErrorDeshacer("escrito_invalido", f"El registro de lo escrito no es válido ({tabla}).")
        salida[tabla] = sorted(lista)
    if clase == CLASE_MOVIMIENTO:
        n = lambda ts: [len(salida[t]) for t in ts]  # noqa: E731
        efectivo, banco = n(gm.TABLAS_EFECTIVO), n(gm.TABLAS_BANCO)
        if len(salida["movimientos_fondos"]) != 1 or sorted((efectivo, banco)) != [[0, 0], [1, 1]]:
            raise ErrorDeshacer("escrito_invalido", "El registro de lo escrito no tiene un único movimiento con un único medio.")
    elif clase == CLASE_PAGO:
        efectivo, banco, otro = (len(salida[t]) for t in ("efectivo_medio_de_pago", "movimientos_cuentas_bancarias", "otro_medio_de_pago"))
        if len(salida["pagos"]) != 1 or len(salida["asientos_contables"]) != 1 or not (efectivo or banco or otro) \
                or efectivo > 1 or banco > 1 or otro > 1 \
                or len(salida["efectivo_medio_de_pago_en_pagos"]) != efectivo \
                or len(salida["movimientos_cuenta_bancaria_en_pagos"]) != banco \
                or len(salida["otro_medio_de_pago_en_pagos"]) != otro \
                or len(salida["asientos_contables_movimientos"]) != 1 + efectivo + banco + otro:
            raise ErrorDeshacer("escrito_invalido", "El registro de lo escrito no tiene una única orden de pago con su asiento y sus medios.")
    elif clase == CLASE_COTIZACION:
        if len(salida["presupuestos"]) != 1 or len(salida["presupuestos_x_clientes"]) != 1 or not salida["items_presupuesto"] \
                or len({len(salida[t]) for t in gct.TABLAS_ESCRITO[2:]}) != 1:
            raise ErrorDeshacer("escrito_invalido", "El registro de lo escrito no tiene una única cotización con sus renglones.")
    elif len(salida["comprobantes_compras"]) != 1:
        raise ErrorDeshacer("escrito_invalido", "El registro de lo escrito no tiene un único comprobante.")
    if not isinstance(escrito.get("huella"), str) or not escrito["huella"]:
        raise ErrorDeshacer("escrito_invalido", "El registro de lo escrito no trae la huella de su contenido.")
    salida["huella"] = escrito["huella"]
    return salida


def _comillas(nombre: str) -> str:
    return '"' + nombre.replace('"', '""') + '"'


def _filas_colgadas(cur, escrito: dict, apuntan: dict[str, str] | None = None) -> list[str]:
    """Tablas del programa (cualquiera que tenga una columna que apunte a lo que escribimos) con filas colgadas
    que NO escribimos nosotros: por ejemplo un producto vinculado al renglón o una nota de crédito aplicada."""
    apuntan = COLUMNAS_QUE_APUNTAN if apuntan is None else apuntan
    cur.execute("""SELECT c.table_name, c.column_name FROM information_schema.columns AS c
                   JOIN information_schema.tables AS t ON t.table_schema = c.table_schema AND t.table_name = c.table_name
                   WHERE c.table_schema = 'public' AND t.table_type = 'BASE TABLE' AND c.column_name = ANY(%s)
                   ORDER BY 1, 2""", (list(apuntan),))
    colgadas = []
    for tabla, columna in cur.fetchall():
        ids = escrito[apuntan[columna]]
        if not ids:
            continue
        sql = f"SELECT count(*) FROM public.{_comillas(tabla)} WHERE {_comillas(columna)} = ANY(%s)"
        params: list = [ids]
        if tabla in COLUMNAS_TODAS:  # las filas propias no cuentan
            pk = COLUMNAS_TODAS[tabla][0]
            sql += f" AND {pk} <> ALL(%s)"
            params.append(escrito.get(tabla) or [0])
        cur.execute(sql, params)
        if cur.fetchone()[0]:
            colgadas.append(f"{tabla}.{columna}")
    return colgadas


# Nombres de columna (por prefijo) que apuntan al movimiento o a sus medios, aunque no tengan una FK declarada.
PREFIJOS_QUE_APUNTAN_MOVIMIENTO = (("fk_id_efectivo_medio_de_pago", "efectivo_medio_de_pago"),
                                   ("fk_id_movimiento_cuenta_bancaria", "movimientos_cuentas_bancarias"))


def _filas_colgadas_movimiento(cur, escrito: dict) -> list[str]:
    """Filas de otras tablas que usan lo que escribió un movimiento (un pago, un recibo, un asiento, una conciliación...).
    Se buscan por las claves foráneas declaradas hacia las cinco tablas (pg_constraint) y por el nombre de la columna
    (`fk_id_movimiento_fondo`, y los que empiezan con `fk_id_efectivo_medio_de_pago` o `fk_id_movimiento_cuenta_bancaria`)."""
    destinos: dict[tuple[str, str], str] = {}
    cur.execute("""SELECT cl.relname, a.attname, rf.relname
                   FROM pg_constraint c
                   JOIN pg_class cl ON cl.oid = c.conrelid JOIN pg_namespace n ON n.oid = cl.relnamespace
                   JOIN pg_class rf ON rf.oid = c.confrelid
                   JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = ANY(c.conkey)
                   WHERE c.contype = 'f' AND n.nspname = 'public' AND rf.relname = ANY(%s)""", (list(gm.TABLAS_ESCRITO),))
    for tabla, columna, referida in cur.fetchall():
        destinos[(tabla, columna)] = referida
    cur.execute("""SELECT c.table_name, c.column_name FROM information_schema.columns AS c
                   JOIN information_schema.tables AS t ON t.table_schema = c.table_schema AND t.table_name = c.table_name
                   WHERE c.table_schema = 'public' AND t.table_type = 'BASE TABLE'""")
    for tabla, columna in cur.fetchall():
        if columna == "fk_id_movimiento_fondo":
            destinos.setdefault((tabla, columna), "movimientos_fondos")
        for prefijo, referida in PREFIJOS_QUE_APUNTAN_MOVIMIENTO:
            if columna.startswith(prefijo):
                destinos.setdefault((tabla, columna), referida)
    colgadas = []
    for (tabla, columna), referida in sorted(destinos.items()):
        ids = escrito.get(referida)
        if not ids:
            continue
        sql = f"SELECT count(*) FROM public.{_comillas(tabla)} WHERE {_comillas(columna)} = ANY(%s)"
        params: list = [ids]
        if tabla in COLUMNAS_TODAS:  # las filas propias no cuentan
            sql += f" AND {COLUMNAS_TODAS[tabla][0]} <> ALL(%s)"
            params.append(escrito.get(tabla) or [0])
        cur.execute(sql, params)
        if cur.fetchone()[0]:
            colgadas.append(f"{tabla}.{columna}")
    return colgadas


# Nombres de columna que apuntan a la orden de pago, a sus medios o a su asiento, aunque no tengan una FK declarada:
# (nombre, es prefijo, tabla a la que apuntan).
COLUMNAS_QUE_APUNTAN_PAGO = (("fk_id_pago", False, "pagos"), ("fk_id_asiento_contable", False, "asientos_contables"),
                             ("fk_id_efectivo_medio_de_pago", True, "efectivo_medio_de_pago"),
                             ("fk_id_movimiento_cuenta_bancaria", True, "movimientos_cuentas_bancarias"),
                             ("fk_id_otro_medio_de_pago", True, "otro_medio_de_pago"))


def _filas_colgadas_pago(cur, escrito: dict) -> list[str]:
    """Filas de otras tablas que usan lo que escribió una orden de pago (una imputación hecha por el programa, un recibo, una
    conciliación, un asiento de reversa...). Se buscan por las claves foráneas declaradas hacia las tablas escritas y por el
    nombre de la columna. Las filas propias no cuentan."""
    destinos: dict[tuple[str, str], str] = {}
    cur.execute("""SELECT cl.relname, a.attname, rf.relname
                   FROM pg_constraint c
                   JOIN pg_class cl ON cl.oid = c.conrelid JOIN pg_namespace n ON n.oid = cl.relnamespace
                   JOIN pg_class rf ON rf.oid = c.confrelid
                   JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = ANY(c.conkey)
                   WHERE c.contype = 'f' AND n.nspname = 'public' AND rf.relname = ANY(%s)""", (list(gp.TABLAS_ESCRITO),))
    for tabla, columna, referida in cur.fetchall():
        destinos[(tabla, columna)] = referida
    cur.execute("""SELECT c.table_name, c.column_name FROM information_schema.columns AS c
                   JOIN information_schema.tables AS t ON t.table_schema = c.table_schema AND t.table_name = c.table_name
                   WHERE c.table_schema = 'public' AND t.table_type = 'BASE TABLE'""")
    for tabla, columna in cur.fetchall():
        for nombre, prefijo, referida in COLUMNAS_QUE_APUNTAN_PAGO:
            if columna == nombre or (prefijo and columna.startswith(nombre)):
                destinos.setdefault((tabla, columna), referida)
    colgadas = []
    for (tabla, columna), referida in sorted(destinos.items()):
        ids = escrito.get(referida)
        if not ids:
            continue
        sql = f"SELECT count(*) FROM public.{_comillas(tabla)} WHERE {_comillas(columna)} = ANY(%s)"
        params: list = [ids]
        if tabla in COLUMNAS_TODAS:  # las filas propias no cuentan
            sql += f" AND {COLUMNAS_TODAS[tabla][0]} <> ALL(%s)"
            params.append(escrito.get(tabla) or [0])
        cur.execute(sql, params)
        if cur.fetchone()[0]:
            colgadas.append(f"{tabla}.{columna}")
    return colgadas


def deshacer(cfg: dict[str, str], carga_id, confirmar: bool, base: str | None = None) -> dict:
    """Borra lo que escribió una carga, solo si sigue EXACTAMENTE como se escribió (mismos ids y misma huella de
    contenido) y nada más cuelga de ello. Sin `confirmar` solo informa (sesión de solo lectura, sin bloqueos).
    Sin `base` la carga se busca en la cola; con `base` (una copia) nunca se toca la cola: manda el diario."""
    copia = base if base and base != cfg.get("GARRO_BASE") else None
    nombre_base = _base_de(cfg, copia)
    con = None
    try:
        escrito = _normalizar_escrito(_escrito_de_la_carga(cfg, carga_id, copia))
        movimiento, pago = escrito["clase"] == CLASE_MOVIMIENTO, escrito["clase"] == CLASE_PAGO
        cotizacion = escrito["clase"] == CLASE_COTIZACION
        if copia is None and cotizacion != _es_carga_real(carga_id):
            raise ErrorDeshacer("solo_copia", "En la base real solo se deshace una cotización habilitada (real-...).")
        # Se puede pedir a distancia, así que respeta el mismo interruptor que la escritura (ver qué borraría, no).
        if cotizacion and copia is None and confirmar and not _escritura_real_encendida(cfg):
            raise ErrorDeshacer("apagada", "La escritura en la base real está apagada en esta PC (CARGAS y CARGAS_REAL).")
        tablas = gct.TABLAS_ESCRITO if cotizacion else gm.TABLAS_ESCRITO if movimiento else gp.TABLAS_ESCRITO if pago else TABLAS_ESCRITO
        con = conectar_garro(cfg, solo_lectura=not confirmar, base=copia)
        cur = con.cursor()
        if pago:
            verificar_estructura(cur, *gp.estructura_de(bool(escrito["otro_medio_de_pago"] or escrito["otro_medio_de_pago_en_pagos"])))
            if confirmar:
                cur.execute(LOCK_TABLAS_PAGO)
                # Las filas quedan tomadas hasta el COMMIT: nadie las edita ni las usa entre la comparación y el borrado.
                for t in gp.TABLAS_ESCRITO:
                    if escrito[t]:
                        cur.execute(f'SELECT 1 FROM public."{t}" WHERE {COLUMNAS_TODAS[t][0]} = ANY(%s) ORDER BY {COLUMNAS_TODAS[t][0]} FOR UPDATE',
                                    (escrito[t],))
            cid = escrito["pagos"][0]
            cur.execute("SELECT fk_id_operario FROM pagos WHERE id_pago = %s", (cid,))
            fila = cur.fetchone()
            etiqueta, clave_id = f"La orden de pago {cid}", "pago_id"
        elif movimiento:
            verificar_estructura(cur, gm.COLUMNAS, gm.TIPOS)
            if confirmar:
                cur.execute(LOCK_TABLAS_MOVIMIENTO)
                # Las cinco filas quedan tomadas hasta el COMMIT: nadie las edita ni las usa entre la comparación y el borrado.
                for t in gm.TABLAS_ESCRITO:
                    if escrito[t]:
                        cur.execute(f'SELECT 1 FROM public."{t}" WHERE {COLUMNAS_TODAS[t][0]} = ANY(%s) ORDER BY {COLUMNAS_TODAS[t][0]} FOR UPDATE',
                                    (escrito[t],))
            cid = escrito["movimientos_fondos"][0]
            cur.execute("SELECT fk_id_operario FROM movimientos_fondos WHERE id_movimiento_fondo = %s", (cid,))
            fila = cur.fetchone()
            etiqueta, clave_id = f"El movimiento {cid}", "movimiento_id"
        elif cotizacion:
            verificar_estructura(cur, gct.COLUMNAS, gct.TIPOS)
            if confirmar:
                cur.execute(LOCK_TABLAS_COTIZACION)
                # Las filas quedan tomadas hasta el COMMIT: nadie las edita entre la comparación y el borrado.
                for t in gct.TABLAS_ESCRITO:
                    cur.execute(f'SELECT 1 FROM public."{t}" WHERE {COLUMNAS_TODAS[t][0]} = ANY(%s) ORDER BY {COLUMNAS_TODAS[t][0]} FOR UPDATE',
                                (escrito[t],))
            cid = escrito["presupuestos"][0]
            cur.execute("SELECT fk_id_operario FROM presupuestos WHERE id_presupuesto = %s", (cid,))
            fila = cur.fetchone()
            etiqueta, clave_id = f"La cotización {cid}", "cotizacion_id"
        else:
            verificar_estructura(cur)
            if confirmar:
                cur.execute(LOCK_TABLAS)
            cid = escrito["comprobantes_compras"][0]
            cur.execute("SELECT estado_comprobante_compra, fk_id_operario FROM comprobantes_compras "
                        "WHERE id_comprobante_compra = %s", (cid,))
            fila = cur.fetchone()
            etiqueta, clave_id = f"El comprobante {cid}", "comprobante_id"
        if fila is None:
            raise ErrorDeshacer("no_existe", f"{etiqueta} ya no existe en el programa.")
        cur.execute("SELECT id_operario FROM operarios WHERE nombre_usuario = %s AND habilitado",
                    (cfg.get("CARGAS_OPERARIO", OPERARIO_POR_DEFECTO),))
        operarios = cur.fetchall()
        if not (movimiento or pago or cotizacion) and fila[0] != "activo":
            raise ErrorDeshacer("no_activo", f"{etiqueta} no está activo.")
        if len(operarios) != 1 or fila[-1] != operarios[0][0]:
            raise ErrorDeshacer("no_es_del_bot", f"{etiqueta} no lo cargó el usuario del bot.")
        hijos = _ids_hijos_pago(cur, cid, bool(escrito["otro_medio_de_pago"] or escrito["otro_medio_de_pago_en_pagos"])) if pago else _ids_hijos_movimiento(cur, cid) if movimiento else _ids_hijos_cotizacion(cur, cid) if cotizacion else _ids_hijos(cur, cid)
        for tabla in tablas:
            if hijos[tabla] != escrito[tabla]:
                raise ErrorDeshacer("modificado", f"{etiqueta} fue modificado en el programa "
                                                  f"({tabla}): anularlo desde el programa.")
        if huella(cur, escrito, tablas) != escrito["huella"]:
            raise ErrorDeshacer("modificado", f"{etiqueta} fue modificado en el programa "
                                              "(cambió el contenido de alguna fila): anularlo desde el programa.")
        colgadas = (_filas_colgadas_pago(cur, escrito) if pago else _filas_colgadas_movimiento(cur, escrito) if movimiento
                    else _filas_colgadas(cur, escrito, COLUMNAS_QUE_APUNTAN_COTIZACION) if cotizacion else _filas_colgadas(cur, escrito))
        if colgadas:
            raise ErrorDeshacer("dependencias", f"Hay filas de otras tablas colgadas {'del pago' if pago else 'del movimiento' if movimiento else 'de la cotización' if cotizacion else 'del comprobante'} "
                                                f"{cid} ({', '.join(colgadas)}): anularlo desde el programa.")
        borraria = {t: len(escrito[t]) for t in tablas}
        if not confirmar:
            con.rollback()
            return {"estado": "sin_confirmar", clave_id: cid, "borraria": borraria}

        for tabla in reversed(tablas):
            ids = escrito[tabla]
            if not ids:
                continue
            cur.execute(f'DELETE FROM public."{tabla}" WHERE {COLUMNAS_TODAS[tabla][0]} = ANY(%s)', (ids,))
            if cur.rowcount != len(ids):
                raise AssertionError(f"Se esperaba borrar {len(ids)} filas de {tabla} y se borraron {cur.rowcount}.")
        con.commit()
        resultado = {"estado": "deshecha", clave_id: cid, "borrado": borraria}
        try:
            diario_escribir("deshecha", {"id": carga_id, "clave": None}, nombre_base, escrito=escrito)
        except OSError:
            g.decir(f"{_ahora_txt()} (cargas) AVISO: no se pudo anotar en el diario local la carga {carga_id} deshecha.")
        if copia is None and not cotizacion:
            aviso = f"borrado en Garro; la cola NO quedó actualizada: carga {carga_id}"
            try:
                cola_resolver(cfg, carga_id, "deshecha", resultado)
            except Exception as e:
                g.escribir_traza()
                g.decir(f"{_ahora_txt()} (cargas) {aviso} ({_corto(e)})")
                resultado["aviso"] = aviso
                try:
                    diario_escribir("cola_sin_actualizar", {"id": carga_id, "clave": None}, nombre_base)
                except OSError:
                    pass
        return resultado
    except ErrorDeshacer as e:
        _rollback(con)
        return {"estado": "rechazada", "codigo": e.codigo, "motivo": e.mensaje}
    except ErrorEstructura as e:
        _rollback(con)
        return {"estado": "error", "codigo": "estructura", "motivo": str(e)[:500]}
    except Exception as e:
        g.escribir_traza()
        g.decir(f"{_ahora_txt()} (cargas) deshacer {carga_id}: {_corto(e)}")
        _rollback(con)
        if _es_de_conexion(e):
            return {"estado": "error", "codigo": "sin_conexion", "motivo": MOTIVO_CONEXION}
        return {"estado": "error", "codigo": "excepcion", "motivo": _corto(e)}
    finally:
        if con is not None:
            try:
                con.close()
            except Exception:
                pass


# ------------------------------------------------------------------ comandos

def comprobar_estructura(cfg: dict[str, str], base: str | None = None) -> dict:
    """Prueba de la instalación, solo lectura: la estructura de las tres recetas (compras, movimientos de fondos y pagos) y
    las lecturas de referencia. Si alguna no coincide, el error dice cuál."""
    con = conectar_garro(cfg, solo_lectura=True, base=base)
    try:
        cur = con.cursor()
        problemas, largos, largos_mov = [], {}, {}
        try:
            largos = verificar_estructura(cur)
        except ErrorEstructura as e:
            problemas.append(f"Compras: {e}")
        try:
            largos_mov = verificar_estructura(cur, gm.COLUMNAS, gm.TIPOS)
        except ErrorEstructura as e:
            problemas.append(f"Movimientos de fondos: {e}")
        try:
            largos_pago = verificar_estructura(cur, gp.COLUMNAS_BASE, gp.TIPOS_BASE)
        except ErrorEstructura as e:
            problemas.append(f"Órdenes de pago: {e}")
        # Las tablas de otro medio se informan aparte: un desfase no frena efectivo ni transferencia.
        try:
            verificar_estructura(cur, gp.COLUMNAS_OTRO, gp.TIPOS_OTRO)
            estructura_otro = True
        except ErrorEstructura:
            estructura_otro = False
        if problemas:
            raise ErrorEstructura(" | ".join(problemas))
        ref = leer_referencias(cur, {}, datetime.now(), cfg, largos)
        tipos_ok, tipos_con_problema = [], []
        for tipo_id in gm.TIPOS_HABILITADOS:
            r = leer_referencias_movimiento(cur, {"tipo_mov_id": tipo_id, "cuenta_bancaria_id": gm.CUENTA_BANCARIA}, datetime.now(), cfg, largos_mov)
            t = r.tipo
            bien = t is not None and t.get("es_egreso") is True and t.get("es_ingreso") is False and t.get("genera_asiento") is False
            (tipos_ok if bien else tipos_con_problema).append(tipo_id)
        rp = leer_referencias_pago(cur, {"medios": [{"medio": "transferencia", "cuenta_bancaria_id": gp.CUENTA_BANCARIA}],
                                         "imputacion": {"modo": "automatica"}}, datetime.now(), cfg, largos_pago)
        con.rollback()
    finally:
        con.close()
    return {"estructura": "OK", "usuario_del_bot": ref.operario_id is not None,
            "configuracion_contable": ref.cuenta_proveedores is not None and ref.cuenta_credito_fiscal is not None,
            "cuentas": len(ref.cuentas), "categorias": len(ref.categorias), "regimenes": len(ref.regimenes),
            "movimientos_de_fondos": {
                "tipos_ok": tipos_ok, "tipos_con_problema": tipos_con_problema,
                "caja": r.caja is not None and r.caja.get("habilitada") is True,
                "cuenta_bancaria": r.cuenta_bancaria is not None and r.cuenta_bancaria.get("activa") is True
                and r.cuenta_bancaria.get("plan") == gm.PLAN_CUENTA_BANCARIO},
            "ordenes_de_pago": {
                "caja": rp.caja is not None and rp.caja.get("habilitada") is True,
                "cuenta_bancaria": rp.cuenta_bancaria is not None and rp.cuenta_bancaria.get("activa") is True,
                "cuenta_contable_del_banco_confirmada": rp.cuenta_bancaria is not None
                and rp.cuenta_bancaria.get("plan") in gp.PLANES_BANCO_CONFIRMADOS,
                "cuentas_de_configuracion": (rp.cuenta_proveedores, rp.cuenta_efectivo) == (gp.CUENTA_PROVEEDORES, gp.CUENTA_EFECTIVO),
                "cuenta_otro": rp.cuenta_otro == gp.CUENTA_OTRO, "estructura_otro_medio": estructura_otro,
                "proximo_numero": rp.siguiente_nro_pago}}


def _cargar_archivo(ruta: str, prefijo: str = "copia") -> dict:
    with open(ruta, encoding="utf-8") as f:
        datos = json.load(f)
    if not isinstance(datos, dict):
        raise ValueError("El archivo tiene que ser un objeto JSON.")
    payload = datos["payload"] if isinstance(datos.get("payload"), dict) else datos
    # Id propio en el diario (para poder deshacerla): las cargas por archivo no tienen número de cola.
    return {"id": f"{prefijo}-{int(time.time())}", "clave": str(datos.get("clave") or "archivo"), "modo": "en_seco",
            "retomada": False, "payload": payload}


def _id_de_carga(texto: str):
    return int(texto) if texto.isdigit() else texto


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Carga de compras, movimientos de fondos y órdenes de pago en Gestión Integral (apagada por defecto)")
    grupo = ap.add_mutually_exclusive_group(required=True)
    grupo.add_argument("--pasada", action="store_true", help="procesa la cola de cargas (lo que hace la tarea)")
    grupo.add_argument("--archivo", metavar="CARGA.JSON", help="planifica esa carga contra Garro en solo lectura")
    grupo.add_argument("--deshacer", metavar="N", help="borra lo que escribió la carga N (en una copia: el id que mostró al escribir)")
    grupo.add_argument("--estructura", action="store_true", help="prueba la instalación (solo lectura)")
    ap.add_argument("--escribir", action="store_true", help="con --archivo: la escribe, en una copia (--base) o, sin --base, solo una cotización habilitada en real")
    ap.add_argument("--confirmar", action="store_true", help="con --deshacer: borra de verdad")
    ap.add_argument("--base", help="otra base (una copia) en lugar de GARRO_BASE")
    ap.add_argument("--config", default=os.path.join(AQUI, g.ARCHIVO_CONFIG))
    ap.add_argument("--version", action="version", version=f"garro_escritor {g.VERSION}")
    args = ap.parse_args(argv)
    if args.escribir and not args.archivo:
        ap.error("--escribir va con --archivo")
    if args.confirmar and args.deshacer is None:
        ap.error("--confirmar va con --deshacer")
    if args.pasada and args.base:
        ap.error("--pasada no usa --base: la base real solo se escribe por la cola")
    try:
        sys.stdout.reconfigure(errors="replace")
    except (AttributeError, OSError):
        pass

    try:
        cfg = g.leer_archivo(args.config)
        if args.pasada:
            pasada(cfg)
            return 0
        if args.estructura:
            print(json.dumps(comprobar_estructura(cfg, args.base), ensure_ascii=False, indent=2))
            return 0
        if args.deshacer is not None:
            resultado = deshacer(cfg, _id_de_carga(args.deshacer), args.confirmar, args.base)
            print(json.dumps(resultado, ensure_ascii=False, indent=2, default=str))
            return 0 if resultado["estado"] in ("sin_confirmar", "deshecha") else 1
        # --archivo
        carga = _cargar_archivo(args.archivo, "copia" if args.base or not args.escribir else "real")
        habilitada = args.base is None and gct.habilitada_en_real(carga["payload"].get("propuesta"))
        if args.escribir and not habilitada and (not args.base or args.base == cfg.get("GARRO_BASE")):
            print("Rechazado: --escribir solo se permite con --base de una COPIA distinta de la base real "
                  "(la base real se escribe por la cola, salvo una cotización habilitada).")
            return 2
        resultado = cargar_una(cfg, carga, en_seco=not args.escribir, base=args.base)
        if args.escribir:
            resultado["carga_id"] = carga["id"]  # para deshacerla: --deshacer ID --base COPIA
        print(json.dumps(resultado, ensure_ascii=False, indent=2, default=str))
        return 0 if resultado["estado"] in ("simulada", "cargada") else 1
    except Exception as e:
        g.escribir_traza()
        print(f"ERROR: {g.traducir_error(e, 'origen')}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
