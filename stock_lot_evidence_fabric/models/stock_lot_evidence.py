import hashlib
import hmac

from odoo import _, api, fields, models
from odoo.exceptions import UserError

from odoo.addons.connector_fabric_gateway.models.fabric_queue import company_gateway


def fabric_lot_identifier(secret, lot_id):
    return hmac.new(secret.encode(), f"stock.lot:{lot_id}".encode(), hashlib.sha256).hexdigest()


class FabricQueue(models.Model):
    _inherit = "connector.fabric.queue"

    stock_evidence_id = fields.Many2one("stock.lot.evidence", ondelete="restrict", check_company=True, index=True)


class StockLotEvidence(models.Model):
    _inherit = "stock.lot.evidence"

    fabric_event_type = fields.Selection([
        ("quality_certificate_recorded", "Certificado de calidad"),
        ("harvest_recorded", "Cosecha y traslado"),
        ("receipt_and_freezing_recorded", "Recepción y congelación"),
        ("dispatch_recorded", "Despacho"),
    ], string="Tipo de evento", default="quality_certificate_recorded", required=True)
    fabric_job_ids = fields.One2many("connector.fabric.queue", "stock_evidence_id", groups="base.group_system")
    fabric_state = fields.Selection([
        ("local", "Solo en Odoo"),
        ("queued", "En cola"),
        ("prepared", "Preparado para envío"),
        ("valid", "Confirmado válido"),
        ("invalid", "Registrado inválido"),
        ("failed", "Sin confirmación"),
    ], compute="_compute_fabric_receipt", string="Estado en Fabric")
    fabric_tx_id = fields.Char(compute="_compute_fabric_receipt", string="Transacción Fabric")
    fabric_block = fields.Char(compute="_compute_fabric_receipt", string="Bloque")
    fabric_validation_code = fields.Integer(compute="_compute_fabric_receipt", string="Código de validación")
    fabric_confirmed_at = fields.Datetime(compute="_compute_fabric_receipt", string="Confirmación recibida")
    fabric_error = fields.Char(compute="_compute_fabric_receipt", string="Último error")

    @api.depends("fabric_job_ids.state", "fabric_job_ids.tx_id", "fabric_job_ids.block_number",
                 "fabric_job_ids.validation_code", "fabric_job_ids.confirmed_at", "fabric_job_ids.last_error")
    def _compute_fabric_receipt(self):
        self.check_access("read")
        jobs = self._fabric_jobs_by_evidence()
        for evidence in self:
            job_sudo = jobs.get(evidence.id)
            evidence.fabric_state = job_sudo.state if job_sudo else "local"
            evidence.fabric_tx_id = job_sudo.tx_id if job_sudo else False
            evidence.fabric_block = job_sudo.block_number if job_sudo else False
            evidence.fabric_validation_code = job_sudo.validation_code if job_sudo else 0
            evidence.fabric_confirmed_at = job_sudo.confirmed_at if job_sudo else False
            evidence.fabric_error = job_sudo.last_error if job_sudo else False

    def _fabric_jobs_by_evidence(self):
        # Expose only the receipt for evidence the caller can already read.
        self.check_access("read")
        jobs_sudo = self.env["connector.fabric.queue"].sudo().search([
            ("stock_evidence_id", "in", self.ids),
            ("company_id", "in", self.env.companies.ids),
        ])
        return {job.stock_evidence_id.id: job for job in jobs_sudo}

    @api.model_create_multi
    def create(self, vals_list):
        records = super().create(vals_list)
        records._queue_fabric_evidence(required=False)
        return records

    def action_queue_fabric_evidence(self):
        self.ensure_one()
        self.check_access("read")
        if not self.try_lock_for_update():
            raise UserError(_("La evidencia está ocupada. Intenta nuevamente."))
        self._queue_fabric_evidence(required=True)
        return {"type": "ir.actions.client", "tag": "reload"}

    def _queue_fabric_evidence(self, *, required):
        self.check_access("read")
        self.check_access("create")
        jobs = self._fabric_jobs_by_evidence()
        pending = []
        for evidence in self:
            job_sudo = jobs.get(evidence.id)
            if job_sudo:
                if required and job_sudo.state == "failed":
                    locked_sudo = job_sudo.try_lock_for_update()
                    if not locked_sudo:
                        raise UserError(_("El evento está ocupado. Intenta nuevamente."))
                    locked_sudo.write({
                        "state": "prepared" if locked_sudo.envelope else "queued",
                        "next_attempt_at": fields.Datetime.now(), "attempt_count": 0,
                    })
                continue
            config = company_gateway(evidence.company_id.id)
            secret = config.get("lotSecret") if config else None
            if not isinstance(secret, str) or len(secret) < 32:
                if required:
                    raise UserError(_("Configura el Gateway y el secreto de lotes para esta compañía."))
                continue
            if not evidence.company_id or evidence.company_id not in self.env.companies:
                raise UserError(_("La compañía de la evidencia debe estar activa."))
            anchor = fabric_lot_identifier(secret, evidence.lot_id.id)
            pending.append({
                "company_id": evidence.company_id.id,
                "stock_evidence_id": evidence.id,
                "event_uuid": evidence.event_uuid,
                "channel": config["channel"],
                "payload": {
                    "schemaVersion": 1,
                    "eventId": evidence.event_uuid,
                    "eventType": evidence.fabric_event_type,
                    "lotId": anchor,
                    "recordedAt": evidence.create_date.isoformat(timespec="seconds") + "Z",
                    "certificateSha256": evidence.sha256,
                },
            })
        if pending:
            # The user may create evidence, while delivery state is reserved for the cron.
            self.env["connector.fabric.queue"].sudo().create(pending)
