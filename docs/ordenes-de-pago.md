# Órdenes de pago: qué escribe el programa y qué escribe el bot

Receta de `garro_pagos.py` (escritor en `garro_escritor.py`). Sale del relevamiento automático (`garro.relevamientos`,
diferencias redactadas de cada carga) y de la copia en Supabase, en solo lectura. Acá no hay datos de la empresa: solo la
forma de las filas.

Alcance: pagos en pesos a un proveedor, en efectivo (caja 1) y/o por transferencia (cuenta bancaria 11), y (desde la v1.12.0)
con «otro medio», que se usa para cargar las notas de crédito de proveedores como las carga Administración. Cheques, pagos
a cuenta sin imputar y dólares no se cargan.

## Filas que escribe el programa al guardar una orden de pago

Una transacción:

| Tabla | Filas | Columnas |
|---|---|---|
| `pagos` | 1 | `fk_id_tipo_pago` 1; `nro_suc_pago` 1; `nro_pago` correlativo; proveedor; `fk_id_operario` = quien cargó; `fec_pago` = hora en que se abrió la pantalla (en el bot, la fecha pedida con la hora de la carga, sin microsegundos); `fec_carga_pago` = hora del guardado (sin microsegundos, nunca anterior a `fec_pago`); `obs_pago` `''` |
| `efectivo_medio_de_pago` (efectivo) | 0 o 1 | importe; `imp_equivalente_peso` 1; `fk_id_moneda` 1; `fecha` = `fec_pago`; `fk_id_caja` 1; `es_ctacte` verdadero |
| `efectivo_medio_de_pago_en_pagos` | 0 o 1 | pago, efectivo, `fk_id_caja` 1 |
| `movimientos_cuentas_bancarias` (transferencia) | 0 o 1 | importe; cuenta 11; `tipo_movimiento_cuenta_bancaria` `TRANSFERENCIA BANCARIA`; `fk_id_plan_de_cuenta` = el de la cuenta bancaria; `fec_movimiento_cuenta_bancaria` = `fec_pago`; `nro` `''`; `obs` `''` (sin confirmar); `fec_visado` NULL |
| `movimientos_cuenta_bancaria_en_pagos` | 0 o 1 | pago, movimiento bancario, `fk_id_caja` 1 |
| `otro_medio_de_pago` (otro medio) | 0 o 1 | `des_otro_medio_de_pago` (texto libre, hasta el largo de la columna, hoy 200); `imp_otro_medio_de_pago` = el importe |
| `otro_medio_de_pago_en_pagos` | 0 o 1 | pago, otro medio, `fk_id_caja` 1 |
| `asientos_contables` | 1 | `fec_asiento_contable` = `fec_pago`; `fk_id_operario` = el del pago; `fk_id_pago`; `des` «ORDEN DE PAGO 0001-NNNNNNNN RAZÓN SOCIAL EN MAYÚSCULAS»; `nro_grupo_asiento_contable` = máximo del mes de la fecha + 1; `modulo` NULL; `visado` y `manual` falsos; `es_ctacte` verdadero; cierres falsos |
| `asientos_contables_movimientos` | 1 + medios | debe a la cuenta de proveedores por el total (primero); un haber por medio, el de efectivo antes que el del banco (el otro medio va solo: haber a la cuenta de `fk_id_plan_de_cuenta_otro`, hoy 198); `obs` `''`; el asiento cierra al centavo |
| `pagos_en_comprobantes_compras` | 0 o más | pago, comprobante, importe imputado (2 decimales), `es_saldo_pago_anterior` falso, `imp_neto` = importe / 1,21 redondeado a 2 decimales |

Las cuentas contables de proveedores, de efectivo y de otro medio son las de la configuración contable del programa; la del banco, la de
la cuenta bancaria. Las claves primarias salen de la secuencia de cada tabla.

## Reglas del bot

- Usuario propio (`CARGAS_OPERARIO`) en `fk_id_operario`.
- Fecha del pago: la de la propuesta (hasta 30 días atrás, nunca futura) con la hora de la carga.
- Número: sucursal 1 y el máximo de la sucursal más uno, leído con `pagos` bloqueada. Un número ocupado después de escribir revierte todo.
- Imputación automática: comprobantes activos del proveedor que generan cuenta corriente, sin notas de crédito, con saldo mayor a $0,46; orden por día del comprobante (sin hora), tipo, sucursal y número; se cierran en orden y el último queda parcial. Si el parcial cae en un día con comprobantes de distinto tipo o sucursal que quedan sin cerrar, el desempate no está confirmado: se rechaza (`orden_dudoso`). Un importe mayor que lo adeudado se carga y el resto queda a cuenta (`a_favor`).
- Imputación a un comprobante: el saldo (total completo con descuentos, IVA, impuestos internos y percepciones, menos lo imputado) tiene que alcanzar el pago.
- Rechaza si la cuenta contable del banco no es una confirmada, si las cuentas de la configuración contable cambian o si cambia la estructura de las tablas.

## Otro medio (notas de crédito)

Contrato del medio: `{medio: "otro", importe, descripcion}`, con `referencia {tipo: "nota_credito" | "recibo", punto_venta, numero}` OBLIGATORIA (sin ella, `referencia`).

- Decisiones del 02/12/2026: la fecha del pago es la fecha de la nota de crédito (no la de aprobación) y rige el tope de siempre: una nota de más de 30 días (o futura) se rechaza con `fecha` y se carga a mano; la descripción de una nota es `NC <pv>-<nro>` sin ceros (ej. `NC 9-990`); sirve para todos los proveedores.
- La descripción se escribe tal cual: texto de 1 hasta el largo leído de la columna (200 si no se pudo leer), sin espacios en los bordes ni caracteres de control o de formato (por ejemplo, de ancho cero); si no, `descripcion_otro`. El escritor no recorta. Con una referencia `nota_credito`, la descripción tiene que nombrar ese pv-nro (normalizado); con `recibo` es la forma de pago y no se exige. El reconocimiento del número solo entiende `pv-nro` con guion («NC 9 990» o «N°990» no cuentan: darían falsos positivos con importes).
- Va solo (`otro_solo`), sin cuenta bancaria (`cuenta_invalida`) y con imputación siempre automática (`imputacion_otro` si viene a un comprobante, con `comprobante_id` o con origen de compra). Una nota mayor que la deuda queda a cuenta (`a_favor`); sin deuda, todo a cuenta.
- La cuenta del haber se lee de `planes_de_cuentas_config.fk_id_plan_de_cuenta_otro` y tiene que ser la 198 (`config_contable`); solo se exige en un pago que lleva otro medio.
- Repetidos (`posible_duplicado`, se carga con `confirmar_duplicado: true`): con `referencia`, una descripción de otro medio del proveedor de los últimos 180 días que nombre el mismo punto de venta y número (sin ceros, espacios ni guiones: «NC 9-990» = «nc 0009 - 00000990»; el mismo número con otro punto de venta no cuenta); o un otro medio del proveedor con importe a menos de $1 a ±60 días de la fecha del pago, o con ese importe cargado (`fec_carga_pago`) en los últimos 60 días (Administración atrasa `fec_pago` hasta 44 días y la mayoría de las descripciones no trae número). Además rige el repetido común.
- Notas de crédito cargadas como comprobante (tipos 2, 4 y 14, activas, con cuenta corriente) con fecha de comprobante de los últimos 60 días: si alguna tiene saldo sin aplicar mayor que $1 (`nc_comprobante_pendiente`), se frena y se resuelve a mano. Las más viejas no cuentan (en el espejo, las 11 NC comprobante son de nov/25 a may/26, no tienen imputación y solo 1 figura en `notas_creditos_compras_en_pagos`: mirar todas bloquearía para siempre). El saldo es el total menos lo imputado en `pagos_en_comprobantes_compras`, y una nota con una fila en `notas_creditos_compras_en_pagos` se toma como aplicada (esa tabla no tiene importe). Si la referencia es una nota de crédito que ya existe como comprobante (tipos 2, 4 o 14, mismo punto de venta y número del proveedor, sin límite de fecha y aunque esté anulada: es el lado seguro), `nc_ya_cargada_como_comprobante`.
- `--deshacer` no borra si otra fila (un recibo, un movimiento de fondos) usa el mismo otro medio.
- Las dos tablas nuevas solo se exigen en la verificación de estructura cuando el pago lleva otro medio o el registro de lo escrito trae sus ids: un desfase de ellas no frena efectivo, transferencia ni deshacer un pago de la v1.11 (`--estructura` lo informa aparte como `estructura_otro_medio`). `des_otro_medio_de_pago` puede ser `character varying` o `text`.
- La huella de lo escrito no incluye las dos tablas nuevas cuando no tienen ids: un pago escrito con la v1.11 conserva la suya.
- Permisos nuevos que hay que dar en Garro al usuario de la conexión: INSERT, SELECT y DELETE sobre `otro_medio_de_pago` y `otro_medio_de_pago_en_pagos` (con UPDATE para el `SELECT … FOR UPDATE` del deshacer, como en las demás), y USAGE sobre sus secuencias.

## Pagos repetidos

Mismo proveedor, importe a menos de $1 y `fec_pago` a ±2 días de la fecha pedida: se rechaza con el pago anterior en el detalle para que el bot pregunte; la propuesta con `confirmar_duplicado: true` se carga.

## A relevar en el servidor (no confirmado)

- `obs_movimiento_cuenta_bancaria` y `nro_movimiento_cuenta_bancaria` del movimiento bancario de un pago: el relevamiento las redacta; el bot escribe `''`. `python comparar_pagos.py --perfil` cuenta cómo están en los pagos existentes sin mostrar texto.
- La columna `planes_de_cuentas_config.fk_id_plan_de_cuenta_efectivo` (catálogo del 26/10): el escritor la usa por su nombre; si no existe, frena (`config_contable`).
- Que las claves primarias de las tablas nuevas tengan valor por defecto (secuencia): `--perfil` lo lista.
- Qué número propone el programa a la persona siguiente después de una orden del bot (el programa no guarda un contador en ninguna tabla relevada).
- Que el programa no escriba nada más al guardar una orden (logs, saldos): se confirma comparando una orden del bot en la copia con una de una persona (`comparar_pagos.py`).
- El programa de escritorio abre siempre la base real: lo que se escribe en una copia solo se puede mirar con `comparar_pagos.py`.
