import hashlib
import hmac
import uuid

from odoo import _, api, fields, models
from odoo.exceptions import UserError

from odoo.addons.connector_fabric_gateway.models.fabric_queue import company_gateway


def fabric_lot_identifier(secret, lot_id):
    return hmac.new(secret.encode(), f"stock.lot:{lot_id}".encode(), hashlib.sha256).hexdigest()


class FabricQueue(models.Model):
    _inherit = "connector.fabric.queue"

    stock_evidence_id = fields.Many2one("stock.lot.evidence", ondelete="restrict", check_company=True, index=True)
    certificate_revocation_id = fields.Many2one("stock.lot.evidence", ondelete="restrict", check_company=True, index=True)
    _unique_certificate_revocation = models.Constraint(
        "UNIQUE(certificate_revocation_id)", "Ya existe una solicitud de revocación para este certificado.",
    )

    def _verify_public_fabric_evidence(self):
        self.ensure_one()
        return self.payload.get("schemaVersion") != 4


class StockLotEvidence(models.Model):
    _inherit = "stock.lot.evidence"

    certificate_valid_until = fields.Date(string="Válido hasta (UTC)")
    certificate_revocation_state = fields.Char(compute="_compute_certificate_revocation_state", string="Revocación en Fabric")

    def _compute_certificate_revocation_state(self):
        self.check_access("read")
        jobs = self.env["connector.fabric.queue"].sudo().search([
            ("certificate_revocation_id", "in", self.ids), ("company_id", "in", self.env.companies.ids),
        ])
        labels = dict(jobs._fields["state"]._description_selection(self.env))
        by_evidence = {job.certificate_revocation_id.id: labels[job.state] for job in jobs}
        for evidence in self:
            evidence.certificate_revocation_state = by_evidence.get(evidence.id, False)

    def action_revoke_fabric_certificate(self):
        self.ensure_one()
        if not self.env.user.has_group("stock.group_stock_manager"):
            raise UserError(_("Solo los responsables de Inventario pueden revocar certificados."))
        self.check_access("read")
        if self.company_id not in self.env.companies or self.fabric_event_type != "quality_certificate_recorded":
            raise UserError(_("Selecciona un certificado de una compañía activa."))
        self.lock_for_update(allow_referencing=True)
        issued = self._fabric_jobs_by_evidence().get(self.id)
        if not issued or issued.state != "valid" or issued.validation_code != 0 or not issued.tx_id or not issued.block_number:
            raise UserError(_("Fabric debe confirmar la emisión antes de solicitar la revocación."))
        queue_sudo = self.env["connector.fabric.queue"].sudo()
        revocation = queue_sudo.search([("certificate_revocation_id", "=", self.id)], limit=1)
        if revocation:
            if revocation.state == "failed":
                revocation.lock_for_update(allow_referencing=True)
                revocation.write({
                    "state": "prepared" if revocation.envelope else "queued",
                    "attempt_count": 0, "next_attempt_at": fields.Datetime.now(),
                })
        else:
            event_id = str(uuid.uuid4())
            queue_sudo.create({
                "company_id": issued.company_id.id, "channel": issued.channel, "event_uuid": event_id,
                "certificate_revocation_id": self.id,
                "payload": {
                    "schemaVersion": 5, "eventType": "certificate_revoked", "eventId": event_id,
                    "lotId": issued.payload["lotId"], "certificateEventId": issued.event_uuid,
                    "recordedAt": fields.Datetime.now().isoformat(timespec="seconds") + "Z",
                },
            })
        return {"type": "ir.actions.client", "tag": "reload"}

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
            expiry = (
                evidence.certificate_valid_until
                if evidence.fabric_event_type == "quality_certificate_recorded" else False
            )
            pending.append({
                "company_id": evidence.company_id.id,
                "stock_evidence_id": evidence.id,
                "event_uuid": evidence.event_uuid,
                "channel": config["channel"],
                "payload": {
                    "schemaVersion": 5 if expiry else 1,
                    "eventId": evidence.event_uuid,
                    "eventType": evidence.fabric_event_type,
                    "lotId": anchor,
                    "recordedAt": evidence.create_date.isoformat(timespec="seconds") + "Z",
                    "certificateSha256": evidence.sha256,
                    **({"validUntil": expiry.isoformat()} if expiry else {}),
                },
            })
        if pending:
            # The user may create evidence, while delivery state is reserved for the cron.
            self.env["connector.fabric.queue"].sudo().create(pending)
