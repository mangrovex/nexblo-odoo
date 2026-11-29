import json
import os
from unittest.mock import patch

from odoo.fields import Command
from odoo.tests import Form, TransactionCase

from odoo.addons.stock_lot_evidence_fabric.models.stock_lot_evidence import fabric_lot_identifier


class TestNexbloGenealogy(TransactionCase):
    def test_confirmed_manufacturing_links_consumed_and_produced_lots(self):
        company = self.env.company
        warehouse = self.env["stock.warehouse"].search([("company_id", "=", company.id)], limit=1)
        raw, processed = self.env["product.product"].create([
            {"name": name, "is_storable": True, "tracking": "lot"}
            for name in ("Camarón recibido", "Camarón procesado")
        ])
        first, second, unused, finished = self.env["stock.lot"].create([
            {"name": name, "product_id": product.id, "company_id": company.id}
            for name, product in (("CAM-031-A", raw), ("CAM-031-B", raw), ("CAM-031-C", raw), ("CAM-EXP-031", processed))
        ])
        for lot in first | second:
            self.env["stock.quant"]._update_available_quantity(raw, warehouse.lot_stock_id, 1, lot_id=lot)
        self.env["mrp.bom"].create({
            "product_tmpl_id": processed.product_tmpl_id.id, "product_id": processed.id,
            "product_qty": 1, "bom_line_ids": [Command.create({"product_id": raw.id, "product_qty": 1})],
        })
        with Form(self.env["mrp.production"]) as form:
            form.product_id = processed
            form.product_qty = 2
        order = form.record
        order.action_confirm()
        self.assertFalse(finished.nexblo_input_lot_ids)
        with Form(order) as form:
            form.qty_producing = 2
            form.lot_producing_ids.set(finished)
        processed.fabric_trace_movements = True
        secret = "a" * 64
        config = {company.id: {
            "url": "http://127.0.0.1:8765", "channel": "nexblo",
            "token": "sandbox-placeholder", "lotSecret": secret,
        }}
        with patch.dict(os.environ, {"NEXBLO_FABRIC_COMPANIES": json.dumps(config)}):
            order.button_mark_done()
            order._enqueue_nexblo_transformations()
        self.assertEqual(order.state, "done")
        self.assertEqual(finished.nexblo_input_lot_ids, first | second)
        self.assertEqual(first.nexblo_output_lot_ids, finished)
        self.assertEqual(second.nexblo_output_lot_ids, finished)
        self.assertFalse(unused.nexblo_output_lot_ids)
        job, = self.env["connector.fabric.queue"].search([("mrp_production_id", "=", order.id)])
        self.assertEqual(job.state, "queued")
        self.assertEqual(job.stock_lot_id, finished)
        self.assertEqual(job.payload, {
            "schemaVersion": 3,
            "eventType": "transformation_recorded",
            "eventId": job.event_uuid,
            "lotId": fabric_lot_identifier(secret, finished.id),
            "inputLotIds": sorted(fabric_lot_identifier(secret, lot.id) for lot in first | second),
            "recordedAt": order.date_finished.isoformat(timespec="seconds") + "Z",
        })
