import uuid

from odoo import _, fields, models
from odoo.exceptions import UserError

from odoo.addons.connector_fabric_gateway.models.fabric_queue import company_gateway
from odoo.addons.stock_lot_evidence_fabric.models.stock_lot_evidence import fabric_lot_identifier


class FabricQueue(models.Model):
    _inherit = "connector.fabric.queue"

    mrp_production_id = fields.Many2one("mrp.production", check_company=True, ondelete="restrict", index=True)

    _unique_manufacturing_lot = models.Constraint(
        "UNIQUE(mrp_production_id, stock_lot_id)",
        "Ya existe un evento Nexblo para este lote producido en la orden.",
    )


class MrpProduction(models.Model):
    _inherit = "mrp.production"

    def button_mark_done(self):
        candidates = self.filtered(lambda order: order.state not in ("done", "cancel"))
        result = super().button_mark_done()
        candidates.filtered(lambda order: order.state == "done")._enqueue_nexblo_transformations()
        return result

    def _enqueue_nexblo_transformations(self):
        ready = self.filtered(lambda order: (
            order.state == "done" and order.company_id in self.env.companies
            and order.product_id.tracking == "lot" and order.product_id.product_tmpl_id.sudo().fabric_trace_movements
        ))
        if not ready:
            return
        ready.check_access("read")
        ready.lock_for_update(allow_referencing=True)
        queue_sudo = self.env["connector.fabric.queue"].sudo()
        existing_sudo = queue_sudo.search([("mrp_production_id", "in", ready.ids)])
        existing = {(job.mrp_production_id.id, job.stock_lot_id.id) for job in existing_sudo}
        values = []
        for order in ready:
            finished = order.move_finished_ids.move_line_ids.filtered(lambda line: (
                line.product_id == order.product_id and line.state == "done" and line.quantity > 0 and line.lot_id
            ))
            for lot, lines in finished.grouped("lot_id").items():
                if (order.id, lot.id) in existing:
                    continue
                consumed = lines.consume_line_ids.filtered(lambda line: (
                    line.move_id.raw_material_production_id == order and line.state == "done"
                    and line.company_id == order.company_id and line.quantity > 0 and line.lot_id
                )).lot_id - lot
                if not consumed:
                    raise UserError(_("Registra los lotes consumidos antes de cerrar la transformación Nexblo."))
                config = company_gateway(order.company_id.id)
                secret = config.get("lotSecret") if config else None
                if not isinstance(secret, str) or len(secret) < 32:
                    raise UserError(_("Configura el Gateway y el secreto de lotes para cerrar la transformación Nexblo."))
                event_id = str(uuid.uuid4())
                values.append({
                    "company_id": order.company_id.id,
                    "mrp_production_id": order.id,
                    "stock_lot_id": lot.id,
                    "channel": config["channel"],
                    "event_uuid": event_id,
                    "payload": {
                        "schemaVersion": 3,
                        "eventId": event_id,
                        "eventType": "transformation_recorded",
                        "lotId": fabric_lot_identifier(secret, lot.id),
                        "inputLotIds": sorted(fabric_lot_identifier(secret, item.id) for item in consumed),
                        "recordedAt": order.date_finished.isoformat(timespec="seconds") + "Z",
                    },
                })
        if values:
            queue_sudo.create(values)
