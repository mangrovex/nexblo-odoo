import base64
import binascii
import hashlib
import json
import uuid

from odoo import _, api, fields, models
from odoo.exceptions import ValidationError


MAX_PDF_BYTES = 10 * 1024 * 1024


class StockLotEvidence(models.Model):
    _name = "stock.lot.evidence"
    _description = "Evidencia de lote Nexblo"
    _rec_name = "event_uuid"
    _order = "id desc"
    _check_company_auto = True

    lot_id = fields.Many2one("stock.lot", string="Lote", required=True, ondelete="restrict", check_company=True, index=True)
    company_id = fields.Many2one("res.company", string="Compañía", required=True, readonly=True, index=True)
    lot_reference = fields.Char(string="Código al registrar", required=True, readonly=True)
    event_uuid = fields.Char(string="ID del evento", required=True, readonly=True, copy=False)
    document = fields.Binary(string="Certificado PDF", required=True, attachment=False, copy=False)
    document_name = fields.Char(string="Nombre del archivo")
    sha256 = fields.Char(string="SHA-256", required=True, readonly=True, size=64)
    event_json = fields.Text(string="JSON preparado", compute="_compute_event_json")

    _unique_event = models.Constraint("UNIQUE(event_uuid)", "El ID del evento debe ser único.")
    _unique_document = models.Constraint(
        "UNIQUE(lot_id, sha256)",
        "Ya existe una evidencia con este mismo PDF para el lote.",
    )

    @api.model_create_multi
    def create(self, vals_list):
        self.check_access("create")
        default_lot = self.default_get(["lot_id"]).get("lot_id")
        values = [{**vals, "lot_id": vals.get("lot_id", default_lot)} for vals in vals_list]
        lots = self.env["stock.lot"].browse([vals["lot_id"] for vals in values if vals["lot_id"]]).exists()
        lots.check_access("read")
        lots_by_id = {lot.id: lot for lot in lots}
        for vals in values:
            lot = lots_by_id.get(vals["lot_id"])
            if not lot or not lot.company_id:
                raise ValidationError(_("Selecciona un lote que pertenezca a una compañía."))
            encoded = vals.get("document")
            if not isinstance(encoded, (str, bytes)):
                raise ValidationError(_("Adjunta el certificado en PDF."))
            if len(encoded) > 4 * ((MAX_PDF_BYTES + 2) // 3):
                raise ValidationError(_("El certificado no puede superar 10 MiB."))
            try:
                content = base64.b64decode(encoded, validate=True)
            except (ValueError, binascii.Error) as error:
                raise ValidationError(_("No se pudo leer el certificado PDF.")) from error
            if len(content) > MAX_PDF_BYTES:
                raise ValidationError(_("El certificado no puede superar 10 MiB."))
            if not content.startswith(b"%PDF-") or not content.rstrip().endswith(b"%%EOF"):
                raise ValidationError(_("Adjunta un archivo con formato PDF."))
            vals.update(
                company_id=lot.company_id.id,
                lot_reference=lot.name,
                event_uuid=str(uuid.uuid4()),
                sha256=hashlib.sha256(content).hexdigest(),
            )
        return super().create(values)

    @api.depends("event_uuid", "lot_reference", "sha256", "create_date")
    def _compute_event_json(self):
        for evidence in self:
            evidence.event_json = (
                json.dumps(
                    {
                        "schemaVersion": 1,
                        "eventId": evidence.event_uuid,
                        "eventType": "quality_certificate_recorded",
                        "lot": evidence.lot_reference,
                        "recordedAt": evidence.create_date.isoformat(timespec="seconds") + "Z",
                        "certificateSha256": evidence.sha256,
                    },
                    indent=2,
                    ensure_ascii=False,
                )
                if evidence.create_date
                else False
            )


class StockLot(models.Model):
    _inherit = "stock.lot"

    def action_open_nexblo_evidence(self):
        self.ensure_one()
        self.check_access("read")
        self.env["stock.lot.evidence"].check_access("read")
        return {
            "type": "ir.actions.act_window",
            "name": _("Evidencias Nexblo"),
            "res_model": "stock.lot.evidence",
            "views": [(False, "list"), (False, "form")],
            "domain": [("lot_id", "=", self.id)],
            "context": dict(self.env.context, default_lot_id=self.id),
        }
