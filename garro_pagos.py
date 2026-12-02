"""Órdenes de pago a proveedores en Gestión Integral: planificador.

Decide QUÉ filas habría que escribir para una orden de pago aprobada, igual que las escribe el programa cuando una
persona la carga a mano. Puro: no abre conexiones ni escribe nada (lo usa `garro_escritor.py`).

Alcance: pagos en pesos en efectivo (caja 1) y/o por transferencia (cuenta bancaria 11), de uno o dos medios, o con
«otro medio» (notas de crédito de proveedores, como las carga Administración), que va solo y siempre con imputación
automática. La imputación es `comprobante` (a ESA factura) o `automatica` (la regla del programa: el comprobante más viejo primero);
`a_cuenta` está en el contrato pero no está habilitada. Lo que no está confirmado, no se carga: se levanta
`NoCargable` con un código estable y el pago queda para cargar a mano.

Contrato de la propuesta (`payload.propuesta`):
    clase "pago", proveedor_garro {id}, importe, fecha AAAA-MM-DD, caja 1,
    medios [{medio: "efectivo", importe} | {medio: "transferencia", importe, cuenta_bancaria_id: 11}
            | {medio: "otro", importe, descripcion}  (solo, y con imputacion automatica)],
    referencia {tipo: "nota_credito" | "recibo", punto_venta, numero} (OBLIGATORIA con otro medio: sirve para detectar repetidos;
        con una nota de crédito la descripción tiene que nombrar su pv-nro),
    imputacion {modo: "comprobante", comprobante_id? | origen_compra? ("n8n:<n>" con sufijo opcional ":[a-z]+", solo con dependencia)} | {modo: "automatica"},
    confirmar_duplicado (true solo si la persona dijo que igual se carga), requiere_revision (false).
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal

import garro_cargas as gc
import garro_movimientos as gm
from garro_cargas import NoCargable, _dia, _entero, _numero, numero_lindo, r2

VERSION_RECETA = 1
CLASE = "pago"

TIPO_PAGO = 1
SUCURSAL = 1
CAJA = 1
CUENTA_BANCARIA = 11
CUENTAS_BANCARIAS_HABILITADAS = (CUENTA_BANCARIA,)
MONEDA_PESOS = 1
TIPO_MOVIMIENTO_BANCARIO = "TRANSFERENCIA BANCARIA"
MEDIOS = ("efectivo", "transferencia", "otro")
MODOS = ("comprobante", "automatica")
# Cuentas contables de la configuración del programa, confirmadas contra 78 asientos reales: si cambian, frena.
CUENTA_PROVEEDORES = 89
CUENTA_EFECTIVO = 4
# Haber de un pago con «otro medio» (`planes_de_cuentas_config.fk_id_plan_de_cuenta_otro`), confirmado contra 7 asientos reales.
CUENTA_OTRO = 198
# Cuenta contable de la cuenta bancaria 11 (hoy la 109 «A.R.T. A PAGAR»): si la configuración cambia, frena.
PLANES_BANCO_CONFIRMADOS = (109,)

MAX_DIAS_ATRAS = 30
TOPE_IMPORTE = 1e10
IVA_FACTOR = 1.21
# Un saldo de hasta $0,46 no se imputa en la automática (el programa los salta).
SALDO_INFIMO = 0.46
TOLERANCIA_DUPLICADO = 1.0
DIAS_DUPLICADO = 2
# Repetidos de un pago con otro medio: la descripción que nombra la misma nota (pv-nro) en estos días, o el mismo importe.
DIAS_DUPLICADO_OTRO_DESCRIPCION = 180
DIAS_DUPLICADO_OTRO_IMPORTE = 60
# Y cualquier otro medio con ese importe cargado (`fec_carga_pago`) en los últimos días: Administración atrasa `fec_pago`.
DIAS_DUPLICADO_OTRO_CARGA = 60
# Solo cuentan las notas de crédito cargadas como comprobante con fecha de los últimos días para frenar un pago con otro medio.
DIAS_NC_PENDIENTE = 60
REFERENCIAS_TIPOS = ("nota_credito", "recibo")
LARGO_DESCRIPCION_OTRO = "otro_medio_de_pago.des_otro_medio_de_pago"
LARGO_DESCRIPCION_OTRO_DEFECTO = 200
# Una nota de crédito cargada como comprobante con más saldo sin aplicar que esto frena el pago con otro medio.
TOLERANCIA_NC_PENDIENTE = 1.0
RE_NUMERO_DE_NOTA = re.compile(r"(?<!\d)(\d+)\s*-\s*(\d+)(?!\d)")
# Estados de la carga de la compra de la que depende el pago.
DEPENDENCIA_OK = ("cargada", "simulada")
RE_ORIGEN_COMPRA = re.compile(r"n8n:[0-9]+(:[a-z]+)?")
# Comprobantes que se pueden pagar a mano de uno en uno (Factura A y Remito X) y los que restan (notas de crédito y
# devolución): estos no son candidatos de la imputación automática.
TIPOS_OBJETIVO = (1, 5)
TIPOS_NOTA_DE_CREDITO = (2, 4, 14)

_I, _D, _T, _V, _B = "integer", "double precision", "timestamp without time zone", "character varying", "boolean"

COLUMNAS = {
    "pagos": (
        "id_pago", "fec_pago", "nro_pago", "obs_pago", "nro_suc_pago", "fec_carga_pago", "fk_id_operario",
        "fk_id_proveedor", "fk_id_tipo_pago",
    ),
    "efectivo_medio_de_pago": gm.COLUMNAS["efectivo_medio_de_pago"],
    "efectivo_medio_de_pago_en_pagos": (
        "id_efectivo_medio_de_pago_en_pago", "fk_id_pago", "fk_id_efectivo_medio_de_pago", "fk_id_caja",
    ),
    "otro_medio_de_pago": ("id_otro_medio_de_pago", "des_otro_medio_de_pago", "imp_otro_medio_de_pago"),
    "otro_medio_de_pago_en_pagos": (
        "id_otro_medio_de_pago_en_pago", "fk_id_pago", "fk_id_otro_medio_de_pago", "fk_id_caja",
    ),
    "movimientos_cuentas_bancarias": gm.COLUMNAS["movimientos_cuentas_bancarias"],
    "movimientos_cuenta_bancaria_en_pagos": (
        "id_movimiento_cuenta_bancaria_en_pago", "fk_id_pago", "fk_id_movimiento_cuenta_bancaria", "fk_id_caja",
    ),
    "asientos_contables": gc.COLUMNAS["asientos_contables"],
    "asientos_contables_movimientos": gc.COLUMNAS["asientos_contables_movimientos"],
    "pagos_en_comprobantes_compras": gc.COLUMNAS["pagos_en_comprobantes_compras"],
}

TIPOS = {
    "pagos": {
        "id_pago": _I, "fec_pago": _T, "nro_pago": _D, "obs_pago": _V, "nro_suc_pago": _D, "fec_carga_pago": _T,
        "fk_id_operario": _I, "fk_id_proveedor": _I, "fk_id_tipo_pago": _I,
    },
    "efectivo_medio_de_pago": gm.TIPOS["efectivo_medio_de_pago"],
    "efectivo_medio_de_pago_en_pagos": {
        "id_efectivo_medio_de_pago_en_pago": _I, "fk_id_pago": _I, "fk_id_efectivo_medio_de_pago": _I, "fk_id_caja": _I,
    },
    "movimientos_cuentas_bancarias": gm.TIPOS["movimientos_cuentas_bancarias"],
    "movimientos_cuenta_bancaria_en_pagos": {
        "id_movimiento_cuenta_bancaria_en_pago": _I, "fk_id_pago": _I, "fk_id_movimiento_cuenta_bancaria": _I,
        "fk_id_caja": _I,
    },
    # varchar en Garro; el espejo la declara text: se aceptan las dos.
    "otro_medio_de_pago": {"id_otro_medio_de_pago": _I, "des_otro_medio_de_pago": (_V, "text"), "imp_otro_medio_de_pago": _D},
    "otro_medio_de_pago_en_pagos": {
        "id_otro_medio_de_pago_en_pago": _I, "fk_id_pago": _I, "fk_id_otro_medio_de_pago": _I, "fk_id_caja": _I,
    },
    "asientos_contables": gc.TIPOS["asientos_contables"],
    "asientos_contables_movimientos": gc.TIPOS["asientos_contables_movimientos"],
    "pagos_en_comprobantes_compras": gc.TIPOS["pagos_en_comprobantes_compras"],
}

# Tablas de cada medio: (tabla del medio, tabla del vínculo con el pago).
TABLAS_MEDIO = {
    "efectivo": ("efectivo_medio_de_pago", "efectivo_medio_de_pago_en_pagos"),
    "transferencia": ("movimientos_cuentas_bancarias", "movimientos_cuenta_bancaria_en_pagos"),
    "otro": ("otro_medio_de_pago", "otro_medio_de_pago_en_pagos"),
}
# Orden de escritura (el de borrado es el inverso): el pago primero, las imputaciones al final.
TABLAS_ESCRITO = (
    "pagos", "efectivo_medio_de_pago", "efectivo_medio_de_pago_en_pagos", "movimientos_cuentas_bancarias",
    "movimientos_cuenta_bancaria_en_pagos", "otro_medio_de_pago", "otro_medio_de_pago_en_pagos",
    "asientos_contables", "asientos_contables_movimientos", "pagos_en_comprobantes_compras",
)
# Las dos tablas nuevas solo se exigen en la estructura de un pago que lleva otro medio o cuyo registro trae sus ids: un
# desfase de ellas no puede frenar efectivo ni transferencia ni deshacer un pago de la v1.11.
TABLAS_OTRO = ("otro_medio_de_pago", "otro_medio_de_pago_en_pagos")
COLUMNAS_OTRO = {t: COLUMNAS[t] for t in TABLAS_OTRO}
TIPOS_OTRO = {t: TIPOS[t] for t in TABLAS_OTRO}
COLUMNAS_BASE = {t: c for t, c in COLUMNAS.items() if t not in TABLAS_OTRO}
TIPOS_BASE = {t: c for t, c in TIPOS.items() if t not in TABLAS_OTRO}


def estructura_de(con_otro: bool) -> tuple[dict, dict]:
    """(columnas, tipos) que se verifican para un pago."""
    return (COLUMNAS, TIPOS) if con_otro else (COLUMNAS_BASE, TIPOS_BASE)


# Tablas que no entran a la huella de lo escrito si no tienen ids: así la huella de un pago escrito con v1.11 (que no las
# conocía) sigue siendo la misma.
TABLAS_HUELLA_OPCIONALES = TABLAS_OTRO


class PagoNoCargable(NoCargable):
    """NoCargable con el detalle para que el bot pregunte o explique (por ejemplo, el pago anterior)."""

    def __init__(self, codigo: str, mensaje: str, detalle: dict | None = None):
        super().__init__(codigo, mensaje)
        self.detalle = detalle or {}


@dataclass
class Referencias:
    """Lo que el escritor lee de Gestión Integral, dentro de su transacción, antes de planificar."""

    proveedor: dict | None             # {id, razon_social, activo}
    operario_id: int | None            # el usuario propio del bot en el programa
    caja: dict | None                  # {id, habilitada}
    cuenta_bancaria: dict | None       # {id, activa, plan}
    cuenta_proveedores: int | None     # configuración contable (hoy 89)
    cuenta_efectivo: int | None        # configuración contable (hoy 4)
    siguiente_nro_pago: int | None     # max(nro_pago de la sucursal 1) + 1, calculado con `pagos` bloqueada
    siguiente_grupo: int | None        # próximo número de asiento del MES de la fecha del pago
    objetivo: dict | None = None       # caso comprobante: {id, tipo, suc, nro, total, saldo}
    candidatos: list[dict] = field(default_factory=list)       # automática: {id, fecha, tipo, suc, nro, saldo}
    pagos_parecidos: list[dict] = field(default_factory=list)  # del proveedor: {id, nro, fecha, importe}
    largos: dict[str, int | None] = field(default_factory=dict)  # «tabla.columna» -> largo máximo
    cuenta_otro: int | None = None     # configuración contable (hoy 198); solo se exige en un pago con otro medio
    otros_medios_recientes: list[dict] = field(default_factory=list)  # del proveedor: {id, nro, fecha, descripcion, importe}
    nc_pendientes: list[dict] = field(default_factory=list)    # NC cargadas como comprobante con saldo sin aplicar: {id, tipo, suc, nro, saldo}
    nc_cargada: dict | None = None     # la NC de la referencia, si ya existe como comprobante: {id, tipo, suc, nro}


@dataclass
class Plan:
    pago: dict
    medios: list[dict]            # {medio, importe, tabla, tabla_vinculo, fila, vinculo}; efectivo antes que transferencia
    asiento: dict                 # {fila, movimientos}
    imputaciones: list[dict]      # filas de pagos_en_comprobantes_compras sin `fk_id_pago`
    modo: str                     # comprobante | automatica
    importe: float
    nro_pago: int
    proveedor_id: int
    fecha: date
    imputado: float
    a_favor: float                # importe - imputado: queda a cuenta del proveedor
    duplicado_de: dict | None     # {id, nro, fecha, importe} si hay un pago parecido (y la persona confirmó)
    avisos: list[str]

    def resumen(self) -> dict:
        return {
            "receta": VERSION_RECETA, "clase": CLASE, "modo": self.modo, "importe": r2(self.importe),
            "fecha": self.fecha.isoformat(), "nro_pago": numero_lindo(SUCURSAL, self.nro_pago),
            "proveedor_id": self.proveedor_id,
            "medios": [{"medio": m["medio"], "importe": r2(m["importe"]),
                        **({"descripcion": m["descripcion"]} if m.get("descripcion") is not None else {})} for m in self.medios],
            "asiento": True,
            "imputaciones": [{"comprobante": i["fk_id_comprobante_compra"], "importe": r2(i["imp_pago_en_comprobante_compra"])}
                             for i in self.imputaciones],
            "imputado": r2(self.imputado), "a_favor": r2(self.a_favor),
            "duplicado_de": dict(self.duplicado_de) if self.duplicado_de else None,
            "avisos": list(self.avisos),
        }


def _cent(x: float) -> int:
    """Centavos enteros de un importe (redondeo medio hacia arriba sobre la representación corta)."""
    return int((Decimal(repr(float(x))) * 100).quantize(Decimal(1), rounding=ROUND_HALF_UP))


def _importe_valido(x) -> float | None:
    n = _numero(x)
    if n is None or not 0 < n < TOPE_IMPORTE or r2(n) != n:
        return None
    return n


def _fecha_texto(d) -> str:
    return d.strftime("%d/%m/%Y")


def imputar_automatica(importe: float, candidatos: list[dict]) -> list[tuple[int, float]]:
    """La imputación automática del programa (23 de 23 órdenes imputadas al guardar, análisis del 30/11/2026).

    Candidatos {id, fecha, tipo, suc, nro, saldo}; se saltan los de saldo <= $0,46. Orden: día del comprobante (sin hora),
    tipo, sucursal, número. Se cierran en orden y el último queda parcial. Si el importe supera la suma de los saldos,
    se imputa todo y el resto queda a cuenta (el llamador lo calcula). Si el parcial cae en un día con comprobantes de
    distinto tipo/sucursal sin cerrar del todo, el desempate no está confirmado: `orden_dudoso`."""
    restante = _cent(importe)
    elegibles = []
    for c in candidatos:
        saldo, dia = _numero(c.get("saldo")), _dia(c.get("fecha"))
        tipo, suc, nro, cid = _entero(c.get("tipo")), _entero(c.get("suc")), _entero(c.get("nro")), _entero(c.get("id"))
        if None in (saldo, dia, tipo, suc, nro, cid):
            raise NoCargable("candidatos", "Un comprobante con saldo del proveedor trae datos que no se entienden.")
        if saldo > SALDO_INFIMO:
            elegibles.append({"id": cid, "dia": dia, "par": (tipo, suc), "nro": nro, "saldo": _cent(saldo)})
    elegibles.sort(key=lambda c: (c["dia"], c["par"], c["nro"], c["id"]))

    imputado: dict[int, int] = {}
    for c in elegibles:
        if restante <= 0:
            break
        imputado[c["id"]] = min(restante, c["saldo"])
        restante -= imputado[c["id"]]

    if restante == 0 and imputado:
        ultimo = next(c for c in reversed(elegibles) if c["id"] in imputado)
        grupo = [c for c in elegibles if c["dia"] == ultimo["dia"]]
        sin_cerrar = any(imputado.get(c["id"], 0) < c["saldo"] for c in grupo)
        if sin_cerrar and len({c["par"] for c in grupo}) > 1:
            raise NoCargable("orden_dudoso", f"El importe se acaba en un día con comprobantes de distinto tipo o sucursal "
                                             f"({_fecha_texto(ultimo['dia'])}): no está confirmado cuál cierra primero el programa.")
    return [(c["id"], imputado[c["id"]] / 100) for c in elegibles if c["id"] in imputado]


def _validar_descripcion_otro(m: dict, ref: Referencias) -> str:
    """La descripción del otro medio se escribe tal cual: no se recorta ni se limpia, si no cabe se rechaza."""
    d = m.get("descripcion")
    largo = ref.largos.get(LARGO_DESCRIPCION_OTRO) or LARGO_DESCRIPCION_OTRO_DEFECTO
    if not isinstance(d, str) or d != d.strip() or not 1 <= len(d) <= largo or any(unicodedata.category(c) in ("Cc", "Cf") for c in d):
        raise NoCargable("descripcion_otro", f"La descripción del otro medio tiene que ser un texto de 1 a {largo} caracteres, "
                                             "sin espacios en los bordes ni caracteres de control o de formato.")
    return d


def _validar_medios(p: dict, ref: Referencias) -> tuple[float, list[tuple[str, float, str | None]]]:
    importe = _importe_valido(p.get("importe"))
    if importe is None:
        raise NoCargable("importe", "El importe tiene que ser mayor que cero, a centavos y razonable.")
    medios = p.get("medios")
    if not isinstance(medios, list) or not 1 <= len(medios) <= len(MEDIOS) or not all(isinstance(m, dict) for m in medios):
        raise NoCargable("medios", "El pago tiene que traer uno o dos medios: efectivo y/o transferencia, o un otro medio solo.")
    vistos = [m.get("medio") for m in medios]
    if any(v not in MEDIOS for v in vistos):
        raise NoCargable("medio_no_habilitado", "Solo se cargan pagos en efectivo, por transferencia o con otro medio.")
    if len(set(vistos)) != len(vistos):
        raise NoCargable("medios", "No puede haber dos veces el mismo medio en un pago.")
    if "otro" in vistos and len(vistos) > 1:
        raise NoCargable("otro_solo", "El otro medio se carga solo: no se combina con efectivo ni con transferencia.")
    if _entero(p.get("caja")) != CAJA or ref.caja is None or ref.caja.get("id") != CAJA or ref.caja.get("habilitada") is not True:
        raise NoCargable("caja_invalida", f"La caja tiene que ser la {CAJA} y estar habilitada en el programa.")
    salida = []
    for m in medios:
        imp = _importe_valido(m.get("importe"))
        if imp is None:
            raise NoCargable("importe", "El importe de cada medio tiene que ser mayor que cero, a centavos y razonable.")
        descripcion = None
        if m["medio"] == "efectivo":
            if m.get("cuenta_bancaria_id") is not None:
                raise NoCargable("cuenta_invalida", "Un pago en efectivo no lleva cuenta bancaria.")
        elif m["medio"] == "otro":
            if m.get("cuenta_bancaria_id") is not None:
                raise NoCargable("cuenta_invalida", "Un pago con otro medio no lleva cuenta bancaria.")
            descripcion = _validar_descripcion_otro(m, ref)
        else:
            c = ref.cuenta_bancaria
            cuenta_id = _entero(m.get("cuenta_bancaria_id"))
            if cuenta_id not in CUENTAS_BANCARIAS_HABILITADAS or c is None or c.get("id") != cuenta_id \
                    or c.get("activa") is not True:
                raise NoCargable("cuenta_invalida", "La transferencia tiene que ser de una cuenta bancaria activa y habilitada.")
            if c.get("plan") not in PLANES_BANCO_CONFIRMADOS:
                raise NoCargable("cuenta_contable_banco", "La cuenta contable de la cuenta bancaria no es la confirmada: "
                                                          "se carga a mano.")
        salida.append((m["medio"], imp, descripcion))
    if sum(_cent(i) for _, i, _ in salida) != _cent(importe):
        raise NoCargable("importe", "Los medios no suman el importe del pago.")
    # Efectivo antes que transferencia: es el orden de los haberes del asiento en los pagos mixtos reales.
    salida.sort(key=lambda x: MEDIOS.index(x[0]))
    return importe, salida


def referencia_de(p: dict) -> tuple[str, int, int] | None:
    """La `referencia` de la propuesta (tipo, punto de venta, número) o None si no la trae; si viene mal, `referencia`."""
    r = p.get("referencia")
    if r is None:
        return None
    pv, nro = (_entero(r.get(k)) for k in ("punto_venta", "numero")) if isinstance(r, dict) else (None, None)
    if not isinstance(r, dict) or r.get("tipo") not in REFERENCIAS_TIPOS or pv is None or nro is None or pv < 1 or nro < 1:
        raise NoCargable("referencia", "La referencia tiene que decir el tipo (nota_credito o recibo), el punto de venta y el número.")
    return r["tipo"], pv, nro


def _numeros_de_la_descripcion(texto) -> set[tuple[int, int]]:
    """Los «pv-nro» que nombra una descripción, sin ceros a la izquierda ni espacios («NC 0009 - 00000990» es 9-990)."""
    return {(int(a), int(b)) for a, b in RE_NUMERO_DE_NOTA.findall(str(texto or ""))}


def _fecha_de_la_propuesta(p: dict) -> date | None:
    f = p.get("fecha")
    if isinstance(f, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", f):
        try:
            return date.fromisoformat(f)
        except ValueError:
            return None
    return None


def _buscar_duplicado_otro(propuesta: dict, ref: Referencias, ahora: datetime | None = None) -> dict | None:
    """El otro medio parecido más reciente del proveedor: una descripción que nombra el mismo pv-nro de la referencia en los
    últimos 180 días (otro punto de venta con el mismo número no cuenta), o el mismo importe (a menos de $1) con otro medio
    a ±60 días de la fecha del pago o cargado (`fec_carga_pago`) en los últimos 60 días respecto de `ahora`.
    Devuelve {id, nro, fecha, importe, motivo} o None."""
    fecha, importe = _fecha_de_la_propuesta(propuesta), _importe_valido(propuesta.get("importe"))
    if fecha is None or importe is None:
        return None
    r = referencia_de(propuesta)
    encontrados = []
    for e in ref.otros_medios_recientes:
        f, imp = _dia(e.get("fecha")), _numero(e.get("importe"))
        if f is None:
            continue
        dias = abs((f - fecha).days)
        por_numero = r is not None and dias <= DIAS_DUPLICADO_OTRO_DESCRIPCION \
            and (r[1], r[2]) in _numeros_de_la_descripcion(e.get("descripcion"))
        carga = _dia(e.get("carga"))
        reciente = ahora is not None and carga is not None and 0 <= (ahora.date() - carga).days <= DIAS_DUPLICADO_OTRO_CARGA
        por_importe = imp is not None and abs(imp - importe) <= TOLERANCIA_DUPLICADO + 1e-9 \
            and (dias <= DIAS_DUPLICADO_OTRO_IMPORTE or reciente)
        if por_numero or por_importe:
            encontrados.append({"id": e.get("id"), "nro": e.get("nro"), "fecha": f.isoformat(),
                                "importe": None if imp is None else r2(imp), "motivo": "numero" if por_numero else "importe"})
    return max(encontrados, key=lambda e: (e["motivo"] == "numero", e["fecha"], e["id"] or 0)) if encontrados else None


def _buscar_duplicado(importe: float, fecha: date, ref: Referencias) -> dict | None:
    """El pago parecido más reciente del proveedor: total a menos de $1 y `fec_pago` a ±2 días."""
    encontrados = []
    for e in ref.pagos_parecidos:
        f, imp = _dia(e.get("fecha")), _numero(e.get("importe"))
        if f is None or imp is None or abs(imp - importe) > TOLERANCIA_DUPLICADO + 1e-9 or abs((f - fecha).days) > DIAS_DUPLICADO:
            continue
        encontrados.append({"id": e.get("id"), "nro": e.get("nro"), "fecha": f.isoformat(), "importe": r2(imp)})
    return max(encontrados, key=lambda e: (e["fecha"], e["id"] or 0)) if encontrados else None


def _imputar(p: dict, importe: float, ref: Referencias, dependencia: dict | None) -> tuple[str, list[tuple[int, float]]]:
    imp = p.get("imputacion")
    modo = imp.get("modo") if isinstance(imp, dict) else None
    if modo == "a_cuenta":
        raise NoCargable("modo_no_habilitado", "Por ahora no se cargan pagos a cuenta sin imputar: se carga a mano.")
    if modo not in MODOS:
        raise NoCargable("imputacion", "La imputación tiene que ser a un comprobante o automática.")
    if any(imp.get(k) is not None for k in ("tipo", "punto_venta", "numero")):
        raise NoCargable("imputacion", "La imputación solo se identifica por el id del comprobante o por el origen de la compra.")
    origen = imp.get("origen_compra")
    if origen is not None and dependencia is None:
        # La compra de la que depende nunca se encoló (o la entrega perdió la dependencia): nunca se paga como un pago suelto.
        raise NoCargable("compra_no_cargada", "El pago depende de una compra que no se cargó: cargá los dos a mano.")
    if dependencia is not None and dependencia.get("estado") not in DEPENDENCIA_OK:
        raise NoCargable("compra_no_cargada", "La compra que se iba a pagar no quedó cargada: cargá los dos a mano.")

    if modo == "automatica":
        return modo, imputar_automatica(importe, ref.candidatos)

    o = ref.objetivo
    if o is None:
        if dependencia is not None:
            raise NoCargable("compra_no_cargada", "La compra que se iba a pagar no quedó cargada: cargá los dos a mano.")
        raise NoCargable("comprobante_inexistente", "No se encontró el comprobante que se iba a pagar.")
    pedido = imp.get("comprobante_id")
    if pedido is None and not (dependencia is not None and isinstance(origen, str) and RE_ORIGEN_COMPRA.fullmatch(origen)):
        raise NoCargable("imputacion", "La imputación a un comprobante tiene que decir cuál: su id o el origen de la compra "
                                       "de la que depende el pago.")
    if pedido is not None and _entero(pedido) != o.get("id"):
        raise NoCargable("referencia_distinta", "El comprobante encontrado en el programa no es el de la propuesta.")
    saldo, total = _numero(o.get("saldo")), _numero(o.get("total"))
    if saldo is None or total is None:
        raise NoCargable("comprobante_inexistente", "El comprobante no trae total y saldo.")
    if saldo <= SALDO_INFIMO:
        raise NoCargable("factura_ya_paga", "El comprobante ya no tiene saldo: está pago.")
    if _cent(importe) > _cent(saldo):
        raise NoCargable("saldo_menor_al_pago", f"El comprobante tiene un saldo (${r2(saldo):.2f}) menor al pago: "
                                                "se carga a mano.")
    return modo, [(o["id"], importe)]


def planificar(propuesta: dict, ref: Referencias, ahora: datetime, total_pesos=None, dependencia: dict | None = None) -> Plan:
    """Valida una orden de pago aprobada y arma el plan. Levanta NoCargable si no corresponde cargarla sola.

    `dependencia`: estado de la carga de la compra de la que depende el pago ({estado: cargada | simulada | ...});
    cualquier estado que no sea cargada o simulada frena el pago."""
    p = propuesta
    if not isinstance(p, dict):
        raise NoCargable("sin_propuesta", "La carga no trae la propuesta.")
    if p.get("requiere_revision") is not False:
        raise NoCargable("requiere_revision", "La lectura quedó marcada para revisar: se carga a mano.")
    if ref.operario_id is None:
        raise NoCargable("sin_operario", "No está el usuario del bot en el programa.")
    pid = gc.proveedor_garro_id(p)
    if pid is None or ref.proveedor is None or ref.proveedor.get("activo") is not True or not ref.proveedor.get("razon_social"):
        raise NoCargable("proveedor", "El proveedor no está elegido o no está activo en el programa.")
    if ref.proveedor.get("id") != pid:
        raise NoCargable("referencia_distinta", "El proveedor encontrado en el programa no es el de la propuesta.")

    importe, medios = _validar_medios(p, ref)
    con_otro = medios[0][0] == "otro"
    if con_otro:
        imp_p = p.get("imputacion")
        if not isinstance(imp_p, dict) or imp_p.get("modo") == "comprobante" or imp_p.get("origen_compra") is not None \
                or imp_p.get("comprobante_id") is not None:
            raise NoCargable("imputacion_otro", "Un pago con otro medio se imputa siempre de forma automática: no a un "
                                                "comprobante ni a una compra.")
        referencia = referencia_de(p)
        if referencia is None:
            raise NoCargable("referencia", "Un pago con otro medio tiene que traer la referencia (nota de crédito o recibo, "
                                           "punto de venta y número).")
        if referencia[0] == "nota_credito" and (referencia[1], referencia[2]) not in _numeros_de_la_descripcion(medios[0][2]):
            raise NoCargable("descripcion_otro", "La descripción de una nota de crédito tiene que nombrar su punto de venta y "
                                                 "número (por ejemplo «NC 9-990»).")
    if total_pesos is not None and (_numero(total_pesos) is None or r2(_numero(total_pesos)) != importe):
        raise NoCargable("importe", "El total de la carga no coincide con el importe del pago.")

    fecha = None
    if isinstance(p.get("fecha"), str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", p["fecha"]):
        try:
            fecha = date.fromisoformat(p["fecha"])
        except ValueError:
            fecha = None
    if fecha is None:
        raise NoCargable("fecha", "El pago no trae una fecha válida.")
    if fecha > ahora.date() or (ahora.date() - fecha).days > MAX_DIAS_ATRAS:
        raise NoCargable("fecha", f"La fecha del pago ({fecha.isoformat()}) es futura o de hace más de {MAX_DIAS_ATRAS} días.")

    if (ref.cuenta_proveedores, ref.cuenta_efectivo) != (CUENTA_PROVEEDORES, CUENTA_EFECTIVO):
        raise NoCargable("config_contable", "La configuración contable (cuentas de proveedores y de efectivo) no es la confirmada.")
    if con_otro and ref.cuenta_otro != CUENTA_OTRO:
        raise NoCargable("config_contable", f"La cuenta contable de «otro medio» de la configuración no es la confirmada ({CUENTA_OTRO}).")
    nro = _entero(ref.siguiente_nro_pago)
    if nro is None or nro < 1:
        raise NoCargable("sin_numero", "No se pudo calcular el número de la orden de pago.")
    if ref.siguiente_grupo is None:
        raise NoCargable("sin_grupo", "No se pudo calcular el número de asiento del mes.")

    if con_otro:
        if ref.nc_cargada is not None:
            raise PagoNoCargable("nc_ya_cargada_como_comprobante", "Esa nota de crédito ya está cargada como comprobante de compra: "
                                                                   "no se carga también como pago.", dict(ref.nc_cargada))
        pendientes = [c for c in ref.nc_pendientes if abs(_numero(c.get("saldo")) or 0) > TOLERANCIA_NC_PENDIENTE]
        if pendientes:
            raise PagoNoCargable("nc_comprobante_pendiente", "El proveedor tiene notas de crédito cargadas como comprobante con "
                                                             "saldo sin aplicar: se resuelve a mano.", {"comprobantes": pendientes})

    modo, imputado_filas = _imputar(p, importe, ref, dependencia)
    avisos: list[str] = []

    duplicado = (_buscar_duplicado_otro(p, ref, ahora) if con_otro else None) or _buscar_duplicado(importe, fecha, ref)
    if duplicado is not None:
        if p.get("confirmar_duplicado") is not True:
            raise PagoNoCargable(
                "posible_duplicado", f"Hay un pago parecido de ese proveedor (orden {duplicado['nro']}, del "
                                     f"{_fecha_texto(date.fromisoformat(duplicado['fecha']))}, ${duplicado['importe']:.2f}): "
                                     "preguntar si igual se carga.", duplicado)
        avisos.append(f"Se cargó aunque hay un pago parecido (orden {duplicado['nro']}, del "
                      f"{_fecha_texto(date.fromisoformat(duplicado['fecha']))}), confirmado por la persona.")

    momento = datetime.combine(fecha, ahora.time().replace(microsecond=0))
    carga = ahora.replace(microsecond=0)
    pago = {
        "fec_pago": momento, "nro_pago": nro, "obs_pago": "", "nro_suc_pago": SUCURSAL, "fec_carga_pago": carga,
        "fk_id_operario": ref.operario_id, "fk_id_proveedor": pid, "fk_id_tipo_pago": TIPO_PAGO,
    }

    filas_medios, haberes = [], []
    for medio, imp, descripcion in medios:
        tabla, vinculo = TABLAS_MEDIO[medio]
        if medio == "efectivo":
            fila = {"imp_efectivo_medio_de_pago": imp, "imp_equivalente_peso": 1, "fk_id_moneda": MONEDA_PESOS,
                    "fecha": momento, "fk_id_caja": CAJA, "es_ctacte": True}
            cuenta = ref.cuenta_efectivo
        elif medio == "otro":
            fila = {"des_otro_medio_de_pago": descripcion, "imp_otro_medio_de_pago": imp}
            cuenta = ref.cuenta_otro
        else:
            fila = {"nro_movimiento_cuenta_bancaria": "", "imp_movimiento_cuenta_bancaria": imp,
                    "obs_movimiento_cuenta_bancaria": "", "fec_movimiento_cuenta_bancaria": momento,
                    "fk_id_cuenta_bancaria": CUENTA_BANCARIA, "fk_id_plan_de_cuenta": ref.cuenta_bancaria["plan"],
                    "fec_visado_movimiento_cuenta_bancaria": None, "tipo_movimiento_cuenta_bancaria": TIPO_MOVIMIENTO_BANCARIO}
            cuenta = ref.cuenta_bancaria["plan"]
        filas_medios.append({"medio": medio, "importe": imp, "tabla": tabla, "tabla_vinculo": vinculo, "fila": fila,
                             "vinculo": {"fk_id_caja": CAJA}, **({"descripcion": descripcion} if medio == "otro" else {})})
        haberes.append({"es_debe": False, "es_haber": True, "fk_id_plan_de_cuenta": cuenta,
                        "imp_asiento_contable_movimiento": imp, "obs_asiento_contable_movimiento": ""})

    debe = {"es_debe": True, "es_haber": False, "fk_id_plan_de_cuenta": ref.cuenta_proveedores,
            "imp_asiento_contable_movimiento": importe, "obs_asiento_contable_movimiento": ""}
    if _cent(debe["imp_asiento_contable_movimiento"]) != sum(_cent(h["imp_asiento_contable_movimiento"]) for h in haberes):
        raise NoCargable("cuadre", "El asiento no cierra: el debe no es igual a la suma de los haberes.")
    descripcion = f"ORDEN DE PAGO {numero_lindo(SUCURSAL, nro)} {str(ref.proveedor['razon_social']).upper()}"
    largo = ref.largos.get("asientos_contables.des_asiento_contable")
    descripcion = descripcion[:largo] if largo else descripcion
    asiento = {
        "fila": {
            "fec_asiento_contable": momento, "nro_grupo_asiento_contable": ref.siguiente_grupo,
            "des_asiento_contable": descripcion, "fk_id_operario": ref.operario_id,
            "fk_id_cheque_propio": None, "fk_id_asiento_contable": None, "fk_id_recibo": None,
            "fk_id_comprobante_venta": None, "visado": False, "manual": False,
            "nro_orden_manual_asiento_contable": None, "es_cierre_resultado": False, "es_cierre_patrimonial": False,
            "fk_id_ajuste_cuenta_corriente_cliente": None, "fk_id_comprobante_compra": None,
            "fk_id_ajuste_cuenta_corriente_proveedor": None, "fk_id_movimiento_fondo": None, "fk_id_cheque": None,
            "fk_id_movimiento_cuenta_bancaria": None, "modulo": None, "fk_id_deposito_efectivo_a_cuenta_bancaria": None,
            "fk_id_extraccion_efectivo_de_cuenta_bancaria": None, "fk_id_movimiento_caja": None,
            "fk_id_transferencia_entre_cuenta_bancaria": None, "es_ctacte": True, "fk_id_plazo_fijo": None,
            "fk_id_fondo_comun_de_inversion": None,
        },
        "movimientos": [debe] + haberes,
    }

    imputaciones = [{"fk_id_comprobante_compra": cid, "imp_pago_en_comprobante_compra": r2(imp),
                     "es_saldo_pago_anterior": False, "imp_neto_pago_en_comprobante_compra": r2(imp / IVA_FACTOR)}
                    for cid, imp in imputado_filas]
    imputado = sum(_cent(i["imp_pago_en_comprobante_compra"]) for i in imputaciones) / 100
    a_favor = r2(importe - imputado)
    if a_favor > 0:
        avisos.append(f"Quedan ${a_favor:.2f} a favor en la cuenta del proveedor (a cuenta, sin imputar).")
    return Plan(pago=pago, medios=filas_medios, asiento=asiento, imputaciones=imputaciones, modo=modo, importe=importe,
                nro_pago=nro, proveedor_id=pid, fecha=fecha, imputado=imputado, a_favor=a_favor, duplicado_de=duplicado,
                avisos=avisos)
