from odoo import _, api, fields, models
from odoo.exceptions import AccessError


class NexbloRetryBatch(models.Model):
    _name = "stock.nexblo.retry.batch"
    _description = "Lote de reintentos Nexblo"
    _order = "create_date desc, id desc"

    user_id = fields.Many2one("res.users", string="Usuario", required=True, index=True, readonly=True)
    company_ids = fields.Many2many("res.company", string="Compañías", readonly=True)
    attempts = fields.Json(groups="base.group_system", readonly=True)
    omissions = fields.Json(groups="base.group_system", readonly=True)
    attempt_ids = fields.One2many("stock.nexblo.label.print.log", "retry_batch_id", readonly=True)
    operation_type_ids = fields.Many2many(
        "stock.picking.type", string="Tipo de operación", compute="_compute_operation_type_ids",
        search="_search_operation_type_ids",
    )

    @api.depends("attempt_ids.picking_type_id")
    def _compute_operation_type_ids(self):
        for batch in self:
            batch.operation_type_ids = batch.attempt_ids.picking_type_id

    def _search_operation_type_ids(self, operator, value):
        return [("attempt_ids.picking_type_id", operator, value)]

    def action_open_summary(self):
        self.ensure_one()
        self.check_access("read")
        entries = self.sudo().attempts or []
        logs = self.env["stock.nexblo.label.print.log"].browse([entry["id"] for entry in entries])
        readable = {log.id: log for log in logs.exists()._filtered_access("read")}
        return {
            "type": "ir.actions.client",
            "tag": "nexblo_retry_summary",
            "params": {
                "batchId": self.id,
                "reports": [],
                "attempts": [
                    {**entry, "transfer": readable[entry["id"]].picking_id.name if entry["id"] in readable else ""}
                    for entry in entries
                ],
                "skipped": self.sudo().omissions or [],
            },
        }

    def action_retry_attempts(self, attempt_ids):
        self.ensure_one()
        self.check_access("read")
        self.lock_for_update(allow_referencing=True)
        self.invalidate_recordset(["attempts", "omissions"])
        known_ids = {entry["id"] for entry in self.sudo().attempts or []}
        if not isinstance(attempt_ids, list) or any(type(i) is not int or i not in known_ids for i in attempt_ids):
            raise AccessError(_("Selecciona solo intentos de este lote de reintentos."))
        return self.env["stock.nexblo.label.print.log"].browse(list(dict.fromkeys(attempt_ids)))._nexblo_retry_batch(self)
