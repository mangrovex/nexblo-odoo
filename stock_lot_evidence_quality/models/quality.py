import hashlib
import json
import math
import secrets
import uuid

from odoo import _, api, fields, models
from odoo.exceptions import UserError, ValidationError

from odoo.addons.connector_fabric_gateway.models.fabric_queue import company_gateway
from odoo.addons.stock_lot_evidence_fabric.models.stock_lot_evidence import fabric_lot_identifier


QUALITY_TYPES = {
    "temperature": "measure",
    "inspection": "passfail",
}
QUALITY_EVENTS = {
    ("incoming", "temperature"): "receipt_temperature_recorded",
    ("incoming", "inspection"): "receipt_inspection_recorded",
    ("outgoing", "temperature"): "dispatch_temperature_recorded",
}
TRANSFER_LOCATIONS = {"incoming": ("supplier", "internal"), "outgoing": ("internal", "customer")}


def quality_digest(evidence):
    return hashlib.sha256(json.dumps(
        evidence, sort_keys=True, separators=(",", ":"), allow_nan=False,
    ).encode()).hexdigest()


class QualityPoint(models.Model):
    _inherit = "quality.point"

    nexblo_receipt_evidence = fields.Selection([
        ("temperature", "Temperatura en °C"),
        ("inspection", "Inspección de recepción"),
    ], string="Evidencia Nexblo", groups="quality.group_quality_manager")

    @api.constrains("nexblo_receipt_evidence", "measure_on", "test_type_id", "norm_unit")
    def _check_nexblo_receipt_evidence(self):
        for point in self.sudo().filtered("nexblo_receipt_evidence"):
            kind = point.nexblo_receipt_evidence
            if point.measure_on != "move_line" or point.test_type != QUALITY_TYPES[kind]:
                raise ValidationError(_("Configura el control por cantidad con el tipo de prueba correspondiente a la evidencia Nexblo."))
            if kind == "temperature" and (point.norm_unit or "").strip() != "°C":
                raise ValidationError(_("Usa °C como unidad de la medición de temperatura Nexblo."))


class FabricQueue(models.Model):
    _inherit = "connector.fabric.queue"

    quality_check_id = fields.Many2one("quality.check", check_company=True, ondelete="restrict", index=True)
    quality_evidence = fields.Json(readonly=True, groups="base.group_system")

    _unique_quality_check = models.Constraint(
        "UNIQUE(quality_check_id)", "El control ya tiene un evento de evidencia Nexblo.",
    )

    def _verify_public_fabric_evidence(self):
        self.ensure_one()
        if self.quality_check_id:
            return bool(self.quality_evidence) and quality_digest(self.quality_evidence) == self.payload.get("qualitySha256")
        return super()._verify_public_fabric_evidence()


class StockLot(models.Model):
    _inherit = "stock.lot"

    def _public_fabric_job_source_domain(self):
        return super()._public_fabric_job_source_domain() | fields.Domain("quality_check_id", "!=", False)


class StockPicking(models.Model):
    _inherit = "stock.picking"

    def _action_done(self):
        candidates = self.filtered(lambda picking: (
            picking.picking_type_code in TRANSFER_LOCATIONS and picking.state not in ("done", "cancel")
        ))
        result = super()._action_done()
        candidates.filtered(lambda picking: picking.state == "done")._enqueue_nexblo_transfer_quality()
        return result

    def _enqueue_nexblo_transfer_quality(self):
        self.check_access("read")
        pickings = self.filtered(lambda picking: (
            picking.state == "done" and picking.picking_type_code in TRANSFER_LOCATIONS
            and picking.company_id in self.env.companies
        ))
        lines = pickings.move_line_ids.filtered(lambda line: (
            line.state == "done" and line.quantity > 0 and line.lot_id
            and line.product_id.tracking == "lot"
            and (line.location_id.usage, line.location_dest_id.usage)
            == TRANSFER_LOCATIONS.get(line.picking_id.picking_type_code)
            and line.product_id.product_tmpl_id.sudo().fabric_trace_movements
        ))
        # Inventory can validate transfers even when Quality has separate permissions.
        checks_sudo = self.env["quality.check"].sudo().search([
            ("picking_id", "in", pickings.ids), ("move_line_id", "in", lines.ids),
            ("point_id.nexblo_receipt_evidence", "!=", False), ("quality_state", "in", ["pass", "fail"]),
        ])
        if not checks_sudo:
            return
        checks_sudo.lock_for_update(allow_referencing=True)
        queue_sudo = self.env["connector.fabric.queue"].sudo()
        recorded_sudo = queue_sudo.search([("quality_check_id", "in", checks_sudo.ids)]).quality_check_id
        values = []
        configs = {}
        for check in checks_sudo - recorded_sudo:
            line = check.move_line_id
            kind = check.point_id.nexblo_receipt_evidence
            event_type = QUALITY_EVENTS.get((check.picking_id.picking_type_code, kind))
            if not event_type or line.picking_id != check.picking_id or check.company_id != line.company_id:
                continue
            company_id = line.company_id.id
            if company_id not in configs:
                configs[company_id] = company_gateway(company_id)
            config = configs[company_id]
            secret = config.get("lotSecret") if config else None
            if not isinstance(secret, str) or len(secret) < 32:
                raise UserError(_("Configura el Gateway y el secreto de lotes para registrar los controles Nexblo."))
            event_id = str(uuid.uuid4())
            recorded_at = (check.control_date or check.picking_id.date_done).isoformat(timespec="seconds") + "Z"
            lot_id = fabric_lot_identifier(secret, line.lot_id.id)
            evidence = {
                "eventId": event_id, "lotId": lot_id, "recordedAt": recorded_at,
                "result": check.quality_state, "nonce": secrets.token_hex(32),
            }
            if kind == "temperature":
                if not math.isfinite(check.measure):
                    raise UserError(_("Registra una temperatura finita en °C."))
                # Preserve the exact decimal representation across JSONB round trips.
                evidence["temperatureC"] = str(check.measure)
            values.append({
                "company_id": company_id, "quality_check_id": check.id, "stock_lot_id": line.lot_id.id,
                "event_uuid": event_id, "channel": config["channel"], "quality_evidence": evidence,
                "payload": {
                    "schemaVersion": 4, "eventType": event_type, "eventId": event_id,
                    "lotId": lot_id, "recordedAt": recorded_at, "qualitySha256": quality_digest(evidence),
                },
            })
        if values:
            queue_sudo.create(values)
