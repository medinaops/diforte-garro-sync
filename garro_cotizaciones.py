"""Carga de cotizaciones (los «presupuestos» del programa) en Gestión Integral: planificador.

Decide QUÉ filas habría que escribir para una cotización a un cliente, igual que las escribe el programa cuando una
persona la carga a mano con renglones de concepto (texto libre). Puro: no abre conexiones ni escribe nada.

En la base real, `garro_escritor.py` escribe solo las que pide producción (`origen = "produccion"`, ver `habilitada_en_real`):
una persona la confirma ahí y el servidor de la nube la controla antes de encolarla. Las demás, solo en una copia de prueba.

Contrato de la propuesta (`payload.propuesta`):
    clase = "cotizacion", cliente_id, pedido ("PED-2026-0001"), fecha y vigencia (AAAA-MM-DD), descuento_pct (7 = 7 % de
    descuento), renglones [{descripcion, cantidad, precio_final (con IVA, por unidad), iva}], total (lo que se cobra, con IVA
    y descuento), requiere_revision = false, parecidas_aceptadas = [ids de cotizaciones del cliente ya revisadas] (opcional),
    parecidas_totales = {"id": total} (obligatorio para cada aceptada si origen = "produccion"): el total con el que se la
    revisó; si en el programa ya es otro, no cuenta como revisada (alguien pudo sumarle este pedido a mano).
    prueba = true (opcional): la observación lo dice, para que nadie la facture. Una de prueba no va a la base real.
    origen = "produccion" (opcional): la pidió una persona desde la plataforma de producción. Es una etiqueta, no una
    autorización: quien autoriza es el permiso para insertar en la cola (`garro.comandos`), más CARGAS y CARGAS_REAL en la PC.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime

from garro_cargas import NoCargable, _entero, _numero, limpiar_texto, r2

VERSION_RECETA = 1
CLASE = "cotizacion"
MONEDA_PESOS = 1
ESTADO = "PENDIENTE"
IVAS = (0.0, 21.0)
MAX_RENGLONES = 25  # el tope del programa («Items del comprobante: 2 de 25»); ninguna de las existentes lo pasa
TOPE_IMPORTE = 1e10
MAX_DIAS = 366
RE_PEDIDO = re.compile(r"PED-\d{4}-\d{1,8}")
ORIGEN_PRODUCCION = "produccion"
MARCA_PRUEBA = "PRUEBA NO FACTURAR"
MARGEN_TOTAL = 20.0  # el programa redondea al guardar una cotización

COLUMNAS = {
    "presupuestos": (
        "id_presupuesto", "fec_presupuesto", "obs_presupuesto", "fec_vig_presupuesto", "fk_id_operario",
        "porc_desc_presupuesto", "cliente_presupuesto", "sumarizar_presupuesto", "fk_id_moneda", "stock",
        "estado_presupuesto", "fec_cambio_estado_presupuesto", "fec_recordatorio_presupuesto",
        "des_recordatorio_presupuesto", "nota_presupuesto", "dias_entrega",
    ),
    "presupuestos_x_clientes": ("id_presupuesto_x_cliente", "fk_id_cliente", "fk_id_presupuesto"),
    "items_presupuesto": (
        "id_item_presupuesto", "can_item_presupuesto", "porc_iva_item_presupuesto", "imp_neto_item_presupuesto",
        "fk_id_presupuesto", "porc_desc_item_presupuesto", "imp_int_item_presupuesto",
    ),
    "conceptos_presupuestos": ("id_concepto_presupuesto", "des_concepto_presupuesto"),
    "conceptos_x_items_presupuesto": (
        "id_concepto_x_item_presupuesto", "fk_id_concepto_presupuesto", "fk_id_item_presupuesto",
    ),
}

_I, _D, _T, _V, _B, _F = "integer", "double precision", "timestamp without time zone", "character varying", "boolean", "date"
TIPOS = {
    "presupuestos": {
        "id_presupuesto": _I, "fec_presupuesto": _F, "obs_presupuesto": _V, "fec_vig_presupuesto": _F,
        "fk_id_operario": _I, "porc_desc_presupuesto": _D, "cliente_presupuesto": _V, "sumarizar_presupuesto": _B,
        "fk_id_moneda": _I, "stock": _B, "estado_presupuesto": _V, "fec_cambio_estado_presupuesto": _T,
        "fec_recordatorio_presupuesto": _T, "des_recordatorio_presupuesto": _V, "nota_presupuesto": _V,
        # Columna que el programa agregó después del relevamiento de octubre de 2026; su valor se copia de las existentes.
        "dias_entrega": (_I, "smallint", _D, _V),
    },
    "presupuestos_x_clientes": {"id_presupuesto_x_cliente": _I, "fk_id_cliente": _I, "fk_id_presupuesto": _I},
    "items_presupuesto": {
        "id_item_presupuesto": _I, "can_item_presupuesto": _D, "porc_iva_item_presupuesto": _D,
        "imp_neto_item_presupuesto": _D, "fk_id_presupuesto": _I, "porc_desc_item_presupuesto": _D,
        "imp_int_item_presupuesto": _D,
    },
    "conceptos_presupuestos": {"id_concepto_presupuesto": _I, "des_concepto_presupuesto": _V},
    "conceptos_x_items_presupuesto": {
        "id_concepto_x_item_presupuesto": _I, "fk_id_concepto_presupuesto": _I, "fk_id_item_presupuesto": _I,
    },
}

# Orden de las tablas en `escrito` (y, al revés, el de borrado): los vínculos al final.
TABLAS_ESCRITO = ("presupuestos", "presupuestos_x_clientes", "items_presupuesto", "conceptos_presupuestos",
                  "conceptos_x_items_presupuesto")


@dataclass
class Referencias:
    """Lo que el escritor lee de Gestión Integral, dentro de su transacción, antes de planificar."""

    cliente: dict | None              # {id, razon_social, activo}
    operario_id: int | None           # el usuario propio del bot en el programa
    existentes: list[dict] = field(default_factory=list)  # {id, obs, fecha, estado, del_cliente}
    largos: dict[str, int | None] = field(default_factory=dict)  # «tabla.columna» -> largo máximo
    dias_entrega: object = None       # el valor más común en las últimas cotizaciones cargadas por personas


@dataclass
class Plan:
    cotizacion: dict
    cliente_id: int
    items: list[dict]                 # {"fila": items_presupuesto sin claves, "concepto": texto}
    total: float
    pedido: str
    avisos: list[str]

    def resumen(self) -> dict:
        return {
            "receta": VERSION_RECETA, "clase": CLASE, "cliente_id": self.cliente_id, "pedido": self.pedido,
            "fecha": self.cotizacion["fec_presupuesto"].isoformat(), "vigencia": self.cotizacion["fec_vig_presupuesto"].isoformat(),
            "descuento": self.cotizacion["porc_desc_presupuesto"], "renglones": len(self.items), "total": self.total,
            "conceptos": [i["concepto"] for i in self.items], "asiento": False, "avisos": list(self.avisos),
        }


def habilitada_en_real(propuesta) -> bool:
    """Las que pide producción. Las de prueba, nunca: se cargan en una copia."""
    return isinstance(propuesta, dict) and propuesta.get("clase") == CLASE and propuesta.get("origen") == ORIGEN_PRODUCCION \
        and propuesta.get("prueba", False) is False


class YaCargada(NoCargable):
    """El pedido ya tiene su cotización en el programa: quien la pidió se queda con ese número."""

    def __init__(self, existente: dict):
        super().__init__("ya_cargado", f"El pedido ya está cargado en el programa (cotización {existente['id']}).")
        self.cotizacion_id = existente["id"]
        self.del_cliente = bool(existente.get("del_cliente"))
        self.prueba = es_de_prueba(existente)
        self.total = existente.get("total")


def es_de_prueba(existente: dict) -> bool:
    return MARCA_PRUEBA in str(existente.get("obs") or "").upper()


def total_de(items: list[dict], descuento: float) -> float:
    """Lo que se cobra: renglones con IVA y el descuento de cabecera (negativo = descuento), redondeado al final."""
    return r2(sum(i["fila"]["can_item_presupuesto"] * i["fila"]["imp_neto_item_presupuesto"]
                  * (1 + i["fila"]["porc_iva_item_presupuesto"] / 100) for i in items) * (1 + descuento / 100))


def _fecha(texto, nombre: str) -> date:
    if isinstance(texto, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", texto):
        try:
            return date.fromisoformat(texto)
        except ValueError:
            pass
    raise NoCargable("fecha", f"La cotización no trae una {nombre} válida.")


def _con_largo(texto: str, columna: str, largos: dict, codigo: str, que: str) -> str:
    """Nunca se recorta en silencio: si no entra en el programa, no se carga."""
    tope = largos.get(columna)
    if tope and len(texto) > tope:
        raise NoCargable(codigo, f"{que} tiene {len(texto)} caracteres y el programa admite {tope}.")
    return texto


def _item(n: int, crudo, largos: dict) -> dict:
    if not isinstance(crudo, dict):
        raise NoCargable("renglon", f"El renglón {n} vino con una forma inesperada.")
    texto = crudo.get("descripcion")
    # Sin tope acá (limpiar_texto recorta a 200): un texto largo se rechaza en vez de recortarse.
    if not isinstance(texto, str) or len(texto) > 200 or not limpiar_texto(texto):
        raise NoCargable("descripcion", f"El renglón {n} no tiene una descripción válida (de 1 a 200 caracteres).")
    concepto = _con_largo(limpiar_texto(texto), "conceptos_presupuestos.des_concepto_presupuesto", largos, "descripcion",
                          f"La descripción del renglón {n}")
    cantidad, precio, iva = _numero(crudo.get("cantidad")), _numero(crudo.get("precio_final")), _numero(crudo.get("iva"))
    if cantidad is None or cantidad != int(cantidad) or not 0 < cantidad <= 1000:
        raise NoCargable("cantidad", f"La cantidad del renglón {n} tiene que ser un entero mayor que cero.")
    if precio is None or not 0 < precio < TOPE_IMPORTE:
        raise NoCargable("precio", f"El renglón {n} no tiene precio: la cotización se completa antes de cargarla.")
    if iva not in IVAS:
        raise NoCargable("iva", f"El IVA del renglón {n} tiene que ser 21 o 0.")
    return {"concepto": concepto, "fila": {
        "can_item_presupuesto": cantidad,
        "porc_iva_item_presupuesto": iva,
        "imp_neto_item_presupuesto": precio / (1 + iva / 100),  # el programa lo guarda con todos los decimales
        "porc_desc_item_presupuesto": 0.0,
        "imp_int_item_presupuesto": 0.0,
    }}


def planificar(propuesta: dict, ref: Referencias, ahora: datetime) -> Plan:
    """Valida una cotización y arma el plan. Levanta NoCargable si no corresponde cargarla sola."""
    p = propuesta
    if not isinstance(p, dict) or p.get("clase") != CLASE:
        raise NoCargable("sin_propuesta", "La carga no trae una cotización.")
    if p.get("requiere_revision") is not False:
        raise NoCargable("requiere_revision", "La cotización quedó marcada para revisar: se carga a mano.")
    if ref.operario_id is None:
        raise NoCargable("sin_operario", "No está el usuario del bot en el programa.")
    cliente_id = _entero(p.get("cliente_id"))
    if cliente_id is None or ref.cliente is None or ref.cliente.get("id") != cliente_id:
        raise NoCargable("cliente", "El cliente no existe en el programa.")
    if ref.cliente.get("activo") is not True:
        raise NoCargable("cliente", "El cliente no está activo en el programa.")
    nombre = str(ref.cliente.get("razon_social") or "").strip()
    if not nombre:
        raise NoCargable("cliente", "El cliente no tiene razón social en el programa.")
    _con_largo(nombre, "presupuestos.cliente_presupuesto", ref.largos, "cliente", "El nombre del cliente")
    pedido = p.get("pedido")
    if not isinstance(pedido, str) or not RE_PEDIDO.fullmatch(pedido):
        raise NoCargable("pedido", "La cotización tiene que traer el número de pedido.")
    fecha, vigencia = _fecha(p.get("fecha"), "fecha"), _fecha(p.get("vigencia"), "fecha de vigencia")
    if abs((fecha - ahora.date()).days) > MAX_DIAS or not 0 <= (vigencia - fecha).days <= MAX_DIAS:
        raise NoCargable("fecha", "La fecha está muy lejos de hoy o la vigencia es anterior a la fecha.")
    prueba = p.get("prueba", False)
    if not isinstance(prueba, bool):
        raise NoCargable("prueba", "prueba tiene que ser true o false.")
    descuento = _numero(p.get("descuento_pct"))
    if descuento is None or not 0 <= descuento < 100:
        raise NoCargable("descuento", "El descuento tiene que ser un porcentaje de 0 a menos de 100.")

    crudos = p.get("renglones")
    if not isinstance(crudos, list) or not 1 <= len(crudos) <= MAX_RENGLONES:
        raise NoCargable("renglones", f"La cotización tiene que traer entre 1 y {MAX_RENGLONES} renglones.")
    items = [_item(n, crudo, ref.largos) for n, crudo in enumerate(crudos, 1)]
    conceptos = [i["concepto"].casefold() for i in items]
    if len(set(conceptos)) != len(conceptos):
        # El programa junta los renglones iguales al reabrirla y cambia el total: van en uno solo, con la cantidad.
        raise NoCargable("renglon_repetido", "Hay renglones con la misma descripción: van juntos, con la cantidad total.")
    porc = -descuento if descuento else 0.0
    total, pedido_total = total_de(items, porc), _numero(p.get("total"))
    if pedido_total is None or abs(round(total * 100) - round(pedido_total * 100)) > 1:
        raise NoCargable("total", f"El total de la cotización no coincide con sus renglones ({total:.2f}).")

    aceptadas = p.get("parecidas_aceptadas") or []
    if not isinstance(aceptadas, list) or any(_entero(x) is None for x in aceptadas):
        raise NoCargable("parecidas_aceptadas", "parecidas_aceptadas tiene que ser una lista de números de cotización.")
    mismas = [e for e in ref.existentes if re.search(rf"(?<![\w-]){re.escape(pedido)}(?!\d)", str(e.get("obs") or ""))]
    if mismas:  # si hay más de una, la que vale: del cliente y que no sea de prueba
        raise YaCargada(min(mismas, key=lambda e: (not e.get("del_cliente"), es_de_prueba(e), e["id"])))
    totales = p.get("parecidas_totales") or {}
    if not isinstance(totales, dict):
        raise NoCargable("parecidas_aceptadas", "parecidas_totales tiene que ser un objeto {número: total}.")

    def revisada(e: dict) -> bool:
        if e["id"] not in [_entero(x) for x in aceptadas]:
            return False
        if p.get("origen") != ORIGEN_PRODUCCION and str(e["id"]) not in totales:
            return True
        esperado, actual = _numero(totales.get(str(e["id"]))), e.get("total")
        return esperado is not None and actual is not None and abs(actual - esperado) <= MARGEN_TOTAL

    for e in ref.existentes:
        if e.get("del_cliente") and e.get("fecha") == fecha and not revisada(e):
            raise NoCargable("posible_duplicado", f"El cliente ya tiene una cotización con esa fecha (cotización {e['id']}).")

    cotizacion = {
        "fec_presupuesto": fecha,
        "obs_presupuesto": _con_largo(f"{MARCA_PRUEBA + ' - ' if prueba else ''}PEDIDO {pedido}", "presupuestos.obs_presupuesto",
                                      ref.largos, "pedido", "La observación"),
        "fec_vig_presupuesto": vigencia,
        "fk_id_operario": ref.operario_id,
        "porc_desc_presupuesto": porc,
        "cliente_presupuesto": nombre,
        "sumarizar_presupuesto": True,
        "fk_id_moneda": MONEDA_PESOS,
        "stock": False,
        "estado_presupuesto": ESTADO,
        "fec_cambio_estado_presupuesto": ahora.replace(microsecond=0),
        # Así están en las 1503 cotizaciones del programa (perfil del 22/12/2026).
        "fec_recordatorio_presupuesto": None,
        "des_recordatorio_presupuesto": "",
        "nota_presupuesto": "",
        "dias_entrega": ref.dias_entrega,
    }
    return Plan(cotizacion=cotizacion, cliente_id=cliente_id, items=items, total=total, pedido=pedido,
                avisos=[f"dias_entrega = {ref.dias_entrega!r}: el valor más común en las últimas cotizaciones del programa"])
