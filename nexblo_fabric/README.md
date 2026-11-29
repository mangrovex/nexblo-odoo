# Conector Nexblo para Odoo 19 y Hyperledger Fabric

Esta entrega sigue la [propuesta de Nexblo](../../PROPUESTA_HYPERLEDGER_FABRIC_ECUADOR.md).
Incluye la cola reutilizable `connector_fabric_gateway`, la extensión de
Inventario `stock_lot_evidence_fabric`, el servicio privado `gateway/` y el
chaincode `chaincode/`.

## Flujo del piloto de camarón

1. En Inventario, abre un lote de la compañía y entra a **Evidencias Nexblo**.
   Selecciona el tipo de evento y adjunta el PDF de soporte. El flujo admite
   cosecha y traslado, recepción y congelación, despacho y certificado de calidad.
2. Si la compañía está configurada, Odoo guarda la evidencia y el trabajo de
   envío en la misma transacción de PostgreSQL. Para evidencias anteriores,
   usa **Poner en cola / Reintentar** en su ficha.
3. El cron solicita los endosos y guarda el ID de Fabric y el sobre endosado
   antes del envío. En el siguiente paso, el servicio consulta el estado de
   ese mismo ID y entrega el sobre si todavía no obtiene un resultado.
4. Solo un recibo del mismo canal y del mismo ID, con número de bloque y
   código `VALID` (0), marca la evidencia como **Confirmado válido**. Un
   código definitivo distinto de cero queda como **Registrado inválido**.
   Una confirmación incierta se reintenta con espera creciente y, tras ocho
   intentos consecutivos, queda **Sin confirmación**. El reintento manual
   conserva el ID ya preparado.

El ledger recibe un ID de evento, tipo, fecha UTC, huella SHA-256 e
identificador opaco de lote. El chaincode añade el MSP que firma el evento,
y protege su ID contra registros duplicados. El PDF, el código comercial
del lote, las claves y los datos personales quedan fuera del ledger.

## Configurar un entorno de pruebas

1. Despliega `chaincode/` en el canal de pruebas, con el nombre que elijas
   y la política de endoso acordada. El contrato expone `RecordEvent` y
   `GetEvent` por ID de evento.
2. Ejecuta `npm ci` y `npm start` dentro de `gateway/` con Node.js 22 o
   superior. Configura estas variables por instancia del servicio:

   | Variable | Valor |
   |---|---|
   | `FABRIC_PEER_ENDPOINT` | Dirección gRPC del peer con Fabric Gateway |
   | `FABRIC_TLS_CA_FILE` | Ruta al CA TLS del peer |
   | `FABRIC_TLS_HOST` | Nombre DNS del certificado del peer si difiere del endpoint |
   | `FABRIC_MSP_ID` | MSP de la organización que emite |
   | `FABRIC_CERT_FILE`, `FABRIC_KEY_FILE` | Certificado y clave de la identidad institucional |
   | `FABRIC_CHANNEL`, `FABRIC_CHAINCODE` | Canal y nombre de chaincode desplegado |
   | `NEXBLO_GATEWAY_TOKEN` | Credencial HTTP privada compartida con Odoo |
   | `FABRIC_ENVELOPE_SECRET` | Secreto privado y persistente para sellar sobres, distinto del token |
   | `PORT` | Puerto local del adaptador, por defecto 8765 |

   Ambos secretos del adaptador requieren al menos 32 caracteres. Mantén el
   secreto de sobres y la identidad de firma mientras haya transacciones
   preparadas. El servicio
   escucha en loopback. Para Odoo en otro servidor, exponlo solo por una
   red privada a través de un proxy HTTPS con certificado verificable.
3. Instala **Nexblo: Evidencias de lotes en Fabric** en Odoo. Configura
   `NEXBLO_FABRIC_COMPANIES` en el entorno del proceso. Ejemplo de estructura,
   donde `1` es el ID interno de la compañía de Odoo:

   ```json
   {
     "1": {
       "url": "http://127.0.0.1:8765",
       "channel": "nexblo",
       "token": "<mismo token privado del adaptador>",
       "lotSecret": "<secreto aleatorio exclusivo de la compañía y base>"
     }
   }
   ```

   Mantén `lotSecret` estable y con al menos 32 caracteres. Permite derivar
   el mismo ID opaco para las evidencias del lote dentro de esta instalación.
   El mapeo de un mismo lote entre instalaciones de organizaciones distintas
   necesita un intercambio explícito de identificadores y queda para la
   integración de transferencias de la propuesta.

## Eventos automáticos de Inventario

Actualiza `stock_lot_evidence_fabric` a `19.0.2.0.0` y despliega el
chaincode `0.2.0` con la siguiente secuencia del canal antes de activar la
opción. La nueva versión del contrato sigue aceptando las evidencias
documentales del esquema 1.

Como responsable de Inventario, abre el producto de camarón, configura su
seguimiento **Por lotes** y activa **Trazabilidad automática Nexblo**.
Configura también el conector de la compañía. Una vez habilitado, validar
una recepción de proveedor a inventario o un despacho de inventario a cliente
encola un evento por combinación de **transferencia y lote**. Odoo agrupa las
líneas del mismo lote y aplica una restricción única de base de datos a esa
combinación. Los movimientos internos, las devoluciones y los borradores
quedan fuera de este flujo. Si Odoo genera un pedido pendiente por una entrega
parcial, ese pedido tendrá sus propios eventos cuando se valide.

El esquema 2 registra el tipo de movimiento, un ID de evento, el ID opaco
del lote, la fecha UTC y `movementSha256`. La huella corresponde a una
instantánea de las líneas validadas que permanece en Odoo. Estos eventos
pueden generarse sin un PDF. La pestaña **Nexblo** de la transferencia muestra
por lote el estado del envío, el ID de Fabric y, cuando está confirmado, el
bloque y el código de validación.

Si falta la configuración de una compañía para un producto habilitado, Odoo
pide configurarla antes de terminar la transferencia. Una caída de Fabric
con la compañía ya configurada deja el evento en cola para reintentar.

## QR público por lote

Actualiza `stock_lot_evidence_fabric` a `19.0.18.0.0` y reinicia el servicio
`gateway/` con la ruta privada de lectura `/verify`. Funciona con el
chaincode `0.2.0` y los movimientos ya registrados.

1. Verifica que Odoo tenga configurada su URL pública HTTPS en
   `web.base.url` y fíjala con `web.base.url.freeze`.
2. Como responsable de Inventario, abre el lote con al menos una recepción o
   despacho válido en Fabric y pulsa **Publicar QR**. Puedes escanear el PNG
   o copiar el enlace. **Revocar enlace** invalida el QR en Odoo y una
   publicación posterior genera un token distinto.
3. El visitante ve el tipo de movimiento, el día UTC y el bloque de los
   movimientos confirmados. **Verificar en Fabric** vuelve a consultar el
   recibo y el evento del ledger y contrasta sus datos con la cola de Odoo.
   Si el Gateway no responde o la comprobación difiere, la página lo indica.

### Imprimir la etiqueta de lote

Para generar el PDF al validar, abre **Inventario → Configuración → Tipos de
operaciones**, elige una recepción o un despacho y activa **Etiquetas de lote
Nexblo** en **Hardware → Imprimir al validar**. La opción empieza desactivada
y se configura por separado para cada tipo. Al validar, el flujo de informes
de Odoo incluye las etiquetas de los lotes trazados junto con los demás
informes configurados. Esto también funciona para los operadores de Inventario.
Para enviarlo directamente a una impresora, instala
`stock_lot_evidence_fabric_iot` versión `19.0.7.0.0` en Odoo Enterprise con IoT.
Conecta al sistema IoT una impresora
que admita PDF y configura el papel de 75 × 40 mm. En el mismo tipo de operación,
selecciona **Impresora IoT de Nexblo**. Puedes asignar una impresora a recepciones
y otra a despachos. Al validar desde la interfaz de Odoo, IoT enviará el PDF
a esa impresora sin abrir el selector del navegador. Si el campo queda vacío,
Odoo ofrece el PDF. Para el envío directo se requiere que la impresora y el
sistema IoT estén accesibles desde la sesión que valida la transferencia.

Después de validar una recepción o un despacho, un responsable de Inventario
puede pulsar **Imprimir etiquetas Nexblo** en la transferencia. Esta acción
publica el enlace si hace falta y genera un PDF con una etiqueta de 75 × 40 mm
por lote de la transferencia registrado en la cola Nexblo. Imprime al 100 %
para conservar el tamaño. Cada etiqueta incluye el QR de su historial y un
código de barras Code 128 cuando el número de lote usa caracteres ASCII
imprimibles. La impresión puede realizarse mientras Fabric procesa
los eventos. El historial solo muestra los movimientos confirmados como válidos.

Desde la transferencia validada, pulsa **Reimprimir etiquetas Nexblo** para
usar los QR vigentes y la impresora asignada actualmente al tipo de operación,
incluso si la impresión automática está desactivada. Si no hay impresora,
Odoo ofrece el PDF. El botón está disponible para operadores de Inventario.
Si falta un QR o fue revocado, un responsable debe publicarlo desde
**Imprimir etiquetas Nexblo** antes de reimprimir. Una nueva validación con
impresión automática también puede emitir un QR nuevo.

La pestaña **Impresiones Nexblo** de la transferencia lista las solicitudes
de impresión automática, manual y reimpresión con fecha, usuario, impresora
o destino PDF y lotes incluidos. Las solicitudes nuevas muestran su estado y,
si fallan, el motivo. **Aceptada por IoT** indica que IoT recibió el trabajo.
**PDF entregado** indica que el navegador pudo descargar el documento.
Si se interrumpe la sesión antes de informar el resultado, la solicitud
queda pendiente. Las solicitudes anteriores conservan el estado **Sin seguimiento**.

Pulsa **Reintentar** en una fila fallida para abrir un nuevo intento con la
impresora configurada actualmente o generar el PDF. Se conservan el fallo
original y los QR vigentes de los mismos lotes. Si cambió algún QR, usa
**Reimprimir etiquetas Nexblo** para iniciar una solicitud nueva. Tras un
tiempo de espera, comprueba la impresora antes de reintentar.

Para recibir el resultado final por trabajo, actualiza los controladores del
sistema **IoT Linux con CUPS**, reinicia IoT y activa **Confirmar resultado final
con CUPS** en cada tipo de operación que lo requiera. El sistema IoT debe poder
acceder a la URL HTTPS de su base Odoo, incluida la ruta
`/nexblo/iot/print-result`. CUPS informa si el trabajo terminó, fue cancelado o
fue abortado, aunque se cierre el navegador. La cancelación y el aborto permiten
reintentar con el mismo QR desde el historial. Si CUPS no informa un estado
terminal en cinco minutos, se conserva el último estado conocido. Windows
IoT y la descarga de PDF conservan sus estados de aceptación o entrega.
Con la pestaña **Impresiones Nexblo** abierta, los avisos de CUPS actualizan
las filas afectadas mediante el bus de Odoo. Si se corta la conexión, las
filas pendientes se comprueban al reconectar. La instalación de Odoo debe
tener habilitado su WebSocket.

Cuando falla un intento, Odoo envía un aviso a **Conversaciones → Bandeja de
entrada** de quien solicitó las etiquetas. El aviso queda disponible aunque
la recepción o el despacho estén cerrados. **Abrir intento fallido** lleva
al registro exacto con su motivo y el botón **Reintentar**. Cada fallo genera
un aviso por intento, incluso si IoT repite el mismo resultado.
En **Inventario → Configuración → Tipos de operaciones → Hardware**, asigna
**Responsable de fallos Nexblo** para que un responsable de Inventario de esa
compañía reciba el mismo enlace en su bandeja. Si esa persona solicitó las
etiquetas, recibe un solo aviso por el intento.

En **Inventario → Operaciones → Impresiones Nexblo fallidas** se pueden revisar
los fallos pendientes de reintento de las compañías activas. Filtra por tipo
de operación o por el responsable configurado actualmente, o usa **A mi
cargo**. **Reintentar** conserva el QR original si sigue vigente. La fila
sale de esta vista al iniciar un nuevo intento y permanece en el historial
de la transferencia. Si el nuevo intento falla, aparece en la lista.

Para reintentar varias filas, selecciónalas y pulsa **Reintentar
seleccionadas**. Odoo prepara los intentos elegibles con el mismo QR y usa
la impresora actual de cada tipo de operación. Si no hay impresora asignada,
ofrece el PDF. El resumen identifica cada intento omitido y explica el
motivo, por ejemplo si ya se reintentó o cambió su QR.

El QR funciona como un enlace de acceso para quien lo tenga. La página
excluye el código comercial, nombres, documentos, cantidades, ubicaciones,
IDs de transacción y huellas. En el proxy público, limita la tasa de POST
hacia `/nexblo/lote/` y enmascara las rutas con tokens en los registros de
acceso, incluidos los de Odoo. La página desactiva caché e indexación y evita
enviar el enlace como referente a otros sitios.

## Genealogía de fabricación

Instala `stock_lot_evidence_mrp` para consultar en la ficha de Inventario
de cada lote los **Lotes consumidos** y **Lotes producidos**. El módulo toma
las relaciones de las líneas de movimiento completadas por Fabricación. Por
ejemplo, dos lotes de camarón recibido pueden aparecer como entradas de un
lote de camarón procesado que luego se despacha.

Para registrar transformaciones, actualiza el chaincode en el canal Fabric a
`0.3.0`, instala `stock_lot_evidence_mrp` versión `19.0.2.0.0` y activa
**Trazabilidad automática Nexblo** en el producto principal fabricado con
seguimiento por lote. Al cerrar la orden con consumos trazados, Odoo encola
una transformación por orden y lote producido. Fabric recibe identificadores
opacos, el tipo de evento y la fecha. Los nombres de los lotes y las cantidades
permanecen en Odoo. La cola conserva el evento y su transacción preparada
durante los reintentos y registra el resultado final del ledger.

Con `stock_lot_evidence_mrp` **19.0.3.0.0** y
`stock_lot_evidence_fabric` **19.0.19.0.0**, el QR del lote producido incluye
sus transformaciones confirmadas. Un responsable de Inventario puede
publicar el QR desde la ficha del lote una vez confirmada la transformación.
Los lotes de origen se muestran como referencias exclusivas de ese enlace.
**Verificar en Fabric** compara la lista completa de orígenes y el recibo
con el ledger. Los códigos internos, cantidades y referencias de la orden
de fabricación permanecen en Odoo.

## Calidad y temperatura de recepción

Despliega el chaincode `0.5.0` antes de instalar
`stock_lot_evidence_quality` en Odoo Enterprise con Calidad y actualizar
`stock_lot_evidence_fabric` a `19.0.21.0.0`. Activa **Trazabilidad automática
Nexblo** en el producto con seguimiento por lotes. En los puntos de control
aplicables a la recepción, selecciona **Control por cantidad** y configura
**Evidencia Nexblo** para cada control:

- **Temperatura en °C** con una prueba de medición, unidad `°C` y los límites
  aprobados por la planta.
- **Inspección de recepción** con una prueba de aprobación o fallo.

Al validar la recepción se encola un evento por control concluido de una
línea recibida. Odoo conserva una instantánea privada de la medición y el
resultado con un valor aleatorio. Fabric recibe la huella de esa instantánea
y el identificador opaco del lote. El comprador puede verificar que la
evidencia coincide con el ledger desde el QR del lote recibido. La medición,
el resultado y el valor aleatorio permanecen en Odoo. Un recibo válido del
ledger confirma el registro de la evidencia, independientemente del resultado
del control.

Para medir también al despachar, configura un punto **Temperatura en °C**
por cantidad para el tipo de operación de entrega a cliente y actualiza
`stock_lot_evidence_quality` a `19.0.2.0.0`. El mismo QR del lote muestra
los controles de recepción y despacho una vez confirmados en Fabric. Cada
control se verifica por separado y las mediciones permanecen privadas.

## Vigencia y revocación de certificados

Despliega el chaincode `0.6.0`, reinicia el Gateway con el código actualizado
y actualiza `stock_lot_evidence_fabric` a `19.0.22.0.0`. Al registrar un
certificado de calidad en **Evidencias Nexblo**, indica **Válido hasta (UTC)**.
La fecha incluye el día indicado. Los certificados que ya estaban en el
ledger antes de incorporar vigencia se muestran sin fecha registrada.

Una vez confirmada la emisión, un responsable de Inventario puede pulsar
**Solicitar revocación / Reintentar**. Fabric conserva la emisión y registra
la revocación por separado. El contrato acepta la revocación del mismo
lote y de la misma organización emisora. Si el envío agota los reintentos,
el botón vuelve a poner en cola la misma solicitud.

El comprador consulta el estado con **Verificar estado del certificado en
Fabric** desde el mismo QR. El enlace muestra vigente, vencido, revocado o
sin fecha registrada a partir del ledger. El PDF, el nombre de archivo,
la huella y los datos internos quedan fuera del historial público.

El resumen del lote consulta cada dos segundos los intentos pendientes mientras
permanece abierto. Distingue la confirmación de CUPS, la entrega de PDF, los
nuevos fallos y las omisiones, con el motivo de cada resultado.
Pulsa **Reintentar fallidas** desde el resumen para volver a intentar solo los
nuevos fallos. Odoo verifica que el QR siga vigente y muestra cada nuevo
intento en el mismo resumen.

En **Inventario → Operaciones → Lotes de reintento Nexblo**, el usuario que
inició el lote puede volver a abrir su resumen. El historial conserva las
omisiones y agrupa los reintentos posteriores. Al abrirlo, Odoo consulta los
estados y motivos actuales sin volver a enviar los trabajos a impresión.
Filtra por fecha del lote, tipo de operación o estado. **Fallidas pendientes
de reintento** muestra los lotes que aún tienen un intento fallido sin sucesor.
