# Nexblo en Odoo 19

Este módulo prepara evidencias de calidad para lotes de Inventario. Depende de
`stock` y no necesita una red Hyperledger Fabric para instalarse.

1. Instala **Nexblo: Evidencias de lotes** en una base de pruebas.
2. Como responsable de Inventario, abre un lote asignado a una compañía y pulsa
   **Evidencias Nexblo → Nuevo**.
3. Adjunta el certificado PDF (hasta 10 MiB) y guarda el registro. Odoo conserva
   el archivo, calcula SHA-256 sobre sus bytes y muestra el JSON del evento.

El JSON incluye la versión del esquema, el ID del evento, el tipo, el código
del lote al registrarlo, la fecha UTC y la huella. El PDF y su nombre permanecen
en Odoo. Los responsables pueden consultar y crear evidencias de las compañías
activas, y el módulo rechaza una segunda copia idéntica en el mismo lote.

## Guía de desarrollo

La [Propuesta Nexblo](../../PROPUESTA_HYPERLEDGER_FABRIC_ECUADOR.md), en
particular sus secciones 4, 5 y 9, guía los incrementos del producto. El caso de
trabajo es la trazabilidad exportadora de camarón.

- **Entrega actual.** Captura local de evidencias en Inventario. El JSON de Odoo
  permite revisar el evento preparado e incluye el código interno del lote.
- **Sandbox técnico.** La [extensión Fabric](../nexblo_fabric/README.md)
  gestiona la cola transaccional, los reintentos y la confirmación en Fabric
  Gateway. Su contrato usa un identificador opaco de lote y metadatos
  mínimos. El código interno, los PDF y los datos personales quedan fuera
  del ledger.
- **Verificación y trazabilidad.** El sandbox probará el registro y la
  verificación desde otra organización, la consulta por QR y la trazabilidad
  de transferencias y transformaciones del lote.

La evidencia se considerará registrada en la red al recibir confirmación de
una transacción válida en Fabric.
