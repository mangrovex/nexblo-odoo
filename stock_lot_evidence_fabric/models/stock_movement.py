import hashlib
import json
import uuid
from collections import defaultdict

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, UserError, ValidationError

from odoo.addons.connector_fabric_gateway.models.fabric_queue import company_gateway
from odoo.addons.web.controllers.utils import clean_action

from .stock_lot_evidence import fabric_lot_identifier


MOVEMENT_EVENTS = {
    "incoming": ("supplier", "internal", "receipt_recorded"),
    "outgoing": ("internal", "customer", "dispatch_recorded"),
}


class ProductTemplate(models.Model):
    _inherit = "product.template"

    fabric_trace_movements = fields.Boolean(
        string="Trazabilidad automática Nexblo",
        groups="stock.group_stock_manager",
        help="Encola las recepciones de proveedor y despachos a clientes de sus lotes validados.",
    )


class FabricQueue(models.Model):
    _inherit = "connector.fabric.queue"

    stock_picking_id = fields.Many2one("stock.picking", check_company=True, ondelete="restrict", index=True)
    stock_lot_id = fields.Many2one("stock.lot", check_company=True, ondelete="restrict", index=True)
    stock_movement_snapshot = fields.Json(readonly=True, groups="base.group_system")

    _unique_picking_lot = models.Constraint(
        "UNIQUE(stock_picking_id, stock_lot_id)",
        "Ya existe un evento Nexblo para este lote en la transferencia.",
    )


class StockPickingType(models.Model):
    _inherit = "stock.picking.type"

    auto_print_nexblo_labels = fields.Boolean(
        string="Etiquetas de lote Nexblo",
        help="Al validar una recepción o un despacho, publica el QR de los lotes trazados y genera sus etiquetas PDF.",
    )
    nexblo_print_failure_manager_id = fields.Many2one(
        "res.users",
        string="Responsable de fallos Nexblo",
        help="Recibe en su bandeja de Odoo los fallos de impresión Nexblo de este tipo de operación.",
        groups="stock.group_stock_manager",
        ondelete="set null",
    )

    def _nexblo_print_failure_manager(self):
        self.ensure_one()
        return self.nexblo_print_failure_manager_id.filtered(lambda user: (
            user.active and user.has_group("stock.group_stock_manager") and self.company_id in user.company_ids
        ))

    @api.constrains("nexblo_print_failure_manager_id", "company_id")
    def _check_nexblo_print_failure_manager(self):
        for operation in self.filtered("nexblo_print_failure_manager_id"):
            if not operation._nexblo_print_failure_manager():
                raise ValidationError(_("Selecciona un responsable de Inventario activo con acceso a la compañía del tipo de operación."))


class StockPicking(models.Model):
    _inherit = "stock.picking"

    nexblo_label_print_log_ids = fields.One2many(
        "stock.nexblo.label.print.log", "picking_id", groups="stock.group_stock_user", readonly=True,
    )

    fabric_movement_receipts = fields.Text(
        string="Eventos Nexblo",
        compute="_compute_fabric_movement_receipts",
        groups="stock.group_stock_manager",
    )
    fabric_has_printable_labels = fields.Boolean(
        compute="_compute_fabric_movement_receipts",
        groups="stock.group_stock_user",
    )

    @api.depends("state")
    @api.depends_context("uid", "lang", "company")
    def _compute_fabric_movement_receipts(self):
        self.check_access("read")
        jobs_sudo = self.env["connector.fabric.queue"].sudo().search([
            ("stock_picking_id", "in", self.ids),
            ("company_id", "in", self.env.companies.ids),
        ])
        labels = dict(self.env["connector.fabric.queue"].fields_get(["state"])["state"]["selection"])
        by_picking = defaultdict(list)
        printable_pickings = set()
        for job_sudo in jobs_sudo:
            if job_sudo.stock_lot_id.company_id == job_sudo.company_id:
                printable_pickings.add(job_sudo.stock_picking_id.id)
            label = _("%(lot)s · %(state)s", lot=job_sudo.stock_lot_id.name, state=labels[job_sudo.state])
            if job_sudo.block_number:
                label += _(" · Bloque %(block)s · código %(code)s", block=job_sudo.block_number, code=job_sudo.validation_code)
            if job_sudo.tx_id:
                label += "\n" + job_sudo.tx_id
            by_picking[job_sudo.stock_picking_id.id].append(label)
        for picking in self:
            picking.fabric_movement_receipts = "\n".join(by_picking[picking.id]) or False
            picking.fabric_has_printable_labels = (
                picking.state == "done" and picking.picking_type_code in MOVEMENT_EVENTS
                and picking.id in printable_pickings
            )

    def action_print_nexblo_lot_labels(self):
        self.ensure_one()
        if not self.env.user.has_group("stock.group_stock_manager"):
            raise AccessError(_("Solo los responsables de Inventario pueden publicar e imprimir etiquetas Nexblo."))
        self.check_access("read")
        if self.state != "done" or self.company_id not in self.env.companies:
            raise UserError(_("Selecciona una recepción o un despacho validado de una compañía activa."))

        lots = self._nexblo_label_lots()
        if not lots:
            raise UserError(_("La transferencia no tiene lotes con trazabilidad Nexblo para imprimir."))
        for lot in lots:
            lot._publish_fabric_qr(validated_movement=True)
        action = self.env.ref("stock_lot_evidence_fabric.action_report_nexblo_lot_label").report_action(
            lots, config=False,
        )
        action.pop("device_ids", None)
        self._nexblo_log_label_request("manual", action, {self: lots})
        return action

    def _nexblo_label_lots(self):
        return self.env["stock.lot"].union(*self._nexblo_label_lots_by_picking().values()).sorted("id")

    def _nexblo_label_lots_by_picking(self):
        self.check_access("read")
        pickings = self.filtered(lambda picking: picking.state == "done" and picking.company_id in self.env.companies)
        jobs_sudo = self.env["connector.fabric.queue"].sudo().search([
            ("stock_picking_id", "in", pickings.ids),
            ("company_id", "in", pickings.company_id.ids),
            ("stock_lot_id", "!=", False),
        ])
        jobs_sudo = jobs_sudo.filtered(
            lambda job: job.company_id == job.stock_picking_id.company_id == job.stock_lot_id.company_id
        )
        lot_model = self.env["stock.lot"]
        lot_model.browse(jobs_sudo.stock_lot_id.ids).check_access("read")
        return {
            self.browse(picking.id): lot_model.browse(jobs.stock_lot_id.ids).sorted("id")
            for picking, jobs in jobs_sudo.grouped("stock_picking_id").items()
        }

    def _nexblo_label_pickings(self):
        return self.filtered(lambda picking: (
            picking.state == "done" and picking.picking_type_code in MOVEMENT_EVENTS
            and picking.company_id in self.env.companies
        ))

    def _nexblo_published_label_lots(self):
        if not self.env.user.has_group("stock.group_stock_user"):
            raise AccessError(_("Se necesita acceso a Inventario para imprimir etiquetas Nexblo."))
        self.check_access("read")
        if not self or self != self._nexblo_label_pickings():
            raise AccessError(_("Selecciona una recepción o un despacho validado de una compañía activa."))
        lots = self._nexblo_label_lots()
        # Read existing QR links only for the company-scoped lots the operator can read.
        if not lots or not all(lots.sudo().mapped("fabric_public_url")):
            raise UserError(_("La reimpresión requiere un QR vigente para cada lote trazado. Un responsable de Inventario puede publicarlos con Imprimir etiquetas Nexblo."))
        return lots

    def action_reprint_nexblo_lot_labels(self):
        self.ensure_one()
        lots = self._nexblo_published_label_lots()
        return self._nexblo_reprint_action(lots)

    def _nexblo_reprint_action(self, lots):
        action, = self._nexblo_label_report_actions()
        self._nexblo_log_label_request("reprint", action, {self: lots})
        return action

    def _nexblo_label_destination(self, action):
        return _("Impresora elegida en IoT") if action.get("device_ids") else "PDF"

    def _nexblo_label_qr_fingerprint(self, lots):
        urls = lots.sudo().sorted("id").mapped("fabric_public_url")
        return hashlib.sha256(json.dumps(urls).encode()).hexdigest()

    def _nexblo_log_label_request(self, kind, action, lots_by_picking):
        requested_at = fields.Datetime.now()
        values = [{
            "picking_id": picking.id,
            "requested_at": requested_at,
            "user_id": self.env.uid,
            "kind": kind,
            "state": "pending",
            "printer_name": picking._nexblo_label_destination(action),
            "lot_names": ", ".join(lots.mapped("name")),
            "qr_fingerprint": picking._nexblo_label_qr_fingerprint(lots),
        } for picking, lots in lots_by_picking.items() if picking in self]
        # The stock flows validate access and supply the lots. Operators cannot write the log directly.
        if values:
            logs_sudo = self.env["stock.nexblo.label.print.log"].sudo().create(values)
            action["context"] = dict(action["context"], nexblo_print_log_ids=logs_sudo.ids)

    def _get_autoprint_report_actions(self):
        actions = super()._get_autoprint_report_actions()
        if not self.env.user.has_group("stock.group_stock_user"):
            return actions
        pickings = self._nexblo_label_pickings().filtered("picking_type_id.auto_print_nexblo_labels")
        lots_by_picking = pickings._nexblo_label_lots_by_picking()
        lots = self.env["stock.lot"].union(*lots_by_picking.values()).sorted("id")
        if lots:
            for lot in lots:
                lot._publish_fabric_qr(validated_movement=True, automatic=True)
            for action in pickings._nexblo_label_report_actions():
                batch = pickings.browse(action["context"]["active_ids"])
                batch._nexblo_log_label_request("automatic", action, lots_by_picking)
                actions.append(clean_action(action, self.env))
        return actions

    def _nexblo_label_report_actions(self):
        report = self.env.ref("stock_lot_evidence_fabric.action_report_nexblo_transfer_labels")
        return [report.report_action(self, config=False)]

    def _action_done(self):
        candidates = self.filtered(lambda picking: picking.state not in ("done", "cancel") and picking.picking_type_code in MOVEMENT_EVENTS)
        config_by_company = {}
        for picking in candidates:
            if not picking._nexblo_movement_lines():
                continue
            company_id = picking.company_id.id
            if company_id not in config_by_company:
                config_by_company[company_id] = picking._nexblo_company_config()
        result = super()._action_done()
        candidates.filtered(lambda picking: picking.state == "done")._enqueue_nexblo_movements(config_by_company)
        return result

    def _nexblo_movement_lines(self):
        self.ensure_one()
        source, destination, _event = MOVEMENT_EVENTS[self.picking_type_code]
        all_lines = self.move_ids.move_line_ids | self.move_line_ids
        lines = all_lines.filtered(lambda line: (
            line.state != "cancel" and (line.picked or line.state == "done")
            and line.quantity > 0 and line.product_id.tracking == "lot"
            and line.location_id.usage == source and line.location_dest_id.usage == destination
        ))
        # The opt-in is manager-controlled, but warehouse operators can validate transfers.
        enabled_templates_sudo = lines.product_id.product_tmpl_id.sudo().filtered("fabric_trace_movements")
        enabled_ids = set(enabled_templates_sudo.ids)
        return lines.filtered(lambda line: line.product_id.product_tmpl_id.id in enabled_ids)

    def _nexblo_company_config(self):
        self.ensure_one()
        config = company_gateway(self.company_id.id)
        secret = config.get("lotSecret") if config else None
        if not isinstance(secret, str) or len(secret) < 32:
            raise UserError(_("Configura Nexblo para %(company)s antes de validar esta transferencia.", company=self.company_id.name))
        return config

    def _enqueue_nexblo_movements(self, config_by_company):
        if not self:
            return
        self.check_access("read")
        queue_sudo = self.env["connector.fabric.queue"].sudo()
        existing_sudo = queue_sudo.search([("stock_picking_id", "in", self.ids)])
        already_queued = {(job.stock_picking_id.id, job.stock_lot_id.id) for job in existing_sudo}
        values = []
        for picking in self:
            lines = picking._nexblo_movement_lines().filtered(lambda line: line.state == "done" and line.lot_id)
            if not lines:
                continue
            config = config_by_company.get(picking.company_id.id) or picking._nexblo_company_config()
            recorded_at = picking.date_done.isoformat(timespec="seconds") + "Z"
            event_type = MOVEMENT_EVENTS[picking.picking_type_code][2]
            for lot, lot_lines in lines.grouped("lot_id").items():
                if (picking.id, lot.id) in already_queued:
                    continue
                snapshot = {
                    "transferId": picking.id,
                    "lotId": lot.id,
                    "eventType": event_type,
                    "recordedAt": recorded_at,
                    "lines": [
                        {"id": line.id, "quantity": line.quantity, "uomId": line.product_uom_id.id}
                        for line in lot_lines.sorted("id")
                    ],
                }
                canonical = json.dumps(snapshot, separators=(",", ":"), sort_keys=True).encode()
                event_uuid = str(uuid.uuid4())
                values.append({
                    "company_id": picking.company_id.id,
                    "channel": config["channel"],
                    "event_uuid": event_uuid,
                    "stock_picking_id": picking.id,
                    "stock_lot_id": lot.id,
                    "stock_movement_snapshot": snapshot,
                    "payload": {
                        "schemaVersion": 2,
                        "eventId": event_uuid,
                        "eventType": event_type,
                        "lotId": fabric_lot_identifier(config["lotSecret"], lot.id),
                        "recordedAt": recorded_at,
                        "movementSha256": hashlib.sha256(canonical).hexdigest(),
                    },
                })
        if values:
            # Only the trusted validation hook writes to the cron-owned queue.
            queue_sudo.create(values)
