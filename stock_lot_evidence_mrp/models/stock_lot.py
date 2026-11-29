from odoo import api, fields, models


class StockLot(models.Model):
    _inherit = "stock.lot"

    def _public_fabric_job_source_domain(self):
        return super()._public_fabric_job_source_domain() | fields.Domain("mrp_production_id", "!=", False)

    def _public_fabric_origin_jobs(self):
        self.ensure_one()
        # A public request's current company can differ from the QR's company.
        lot = self.with_context(allowed_company_ids=self.company_id.ids)
        origins = lot.nexblo_input_lot_ids.filtered_domain([("company_id", "=", lot.company_id.id)])
        if not origins:
            return super()._public_fabric_origin_jobs()
        return self.env["connector.fabric.queue"].search(
            lot._confirmed_fabric_jobs_domain() & origins._public_fabric_job_source_domain()
            & fields.Domain("stock_lot_id", "in", origins.ids),
            order="id desc",
        )

    nexblo_move_line_ids = fields.One2many("stock.move.line", "lot_id", readonly=True)
    nexblo_input_lot_ids = fields.Many2many(
        "stock.lot", "nexblo_mrp_input_lot_rel", "lot_id", "input_lot_id",
        string="Lotes consumidos", compute="_compute_nexblo_manufacturing_lots",
    )
    nexblo_output_lot_ids = fields.Many2many(
        "stock.lot", "nexblo_mrp_output_lot_rel", "lot_id", "output_lot_id",
        string="Lotes producidos", compute="_compute_nexblo_manufacturing_lots",
    )

    @api.depends(
        "nexblo_move_line_ids.state", "nexblo_move_line_ids.quantity",
        "nexblo_move_line_ids.consume_line_ids.lot_id", "nexblo_move_line_ids.produce_line_ids.lot_id",
    )
    @api.depends_context("uid", "allowed_company_ids")
    def _compute_nexblo_manufacturing_lots(self):
        lines = self.env["stock.move.line"].search([
            ("lot_id", "in", self.ids),
            ("state", "=", "done"),
            ("quantity", ">", 0),
            ("company_id", "in", self.env.companies.ids),
            "|", ("move_id.production_id", "!=", False), ("move_id.raw_material_production_id", "!=", False),
        ])
        by_lot = lines.grouped("lot_id")
        for lot in self:
            own_lines = by_lot.get(lot, lines.browse())
            inputs = self.browse()
            outputs = self.browse()
            for line in own_lines:
                producing_order = line.move_id.production_id
                consuming_order = line.move_id.raw_material_production_id
                if producing_order:
                    consumed = line.consume_line_ids._filtered_access("read").filtered(lambda other: (
                        other.move_id.raw_material_production_id == producing_order
                        and other.state == "done" and other.quantity > 0 and other.company_id == line.company_id
                    ))
                    inputs |= consumed.lot_id
                if consuming_order:
                    produced = line.produce_line_ids._filtered_access("read").filtered(lambda other: (
                        other.move_id.production_id == consuming_order
                        and other.state == "done" and other.quantity > 0 and other.company_id == line.company_id
                    ))
                    outputs |= produced.lot_id
            lot.nexblo_input_lot_ids = (inputs - lot)._filtered_access("read")
            lot.nexblo_output_lot_ids = (outputs - lot)._filtered_access("read")
