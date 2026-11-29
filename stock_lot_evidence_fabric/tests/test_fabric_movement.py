import hashlib
import json
import os
from unittest.mock import patch

from psycopg2.errors import UniqueViolation

from odoo.exceptions import AccessError, UserError
from odoo.fields import Command
from odoo.tests import TransactionCase, new_test_user
from odoo.tools import mute_logger


class TestFabricMovement(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.company = cls.env.company
        cls.warehouse = cls.env["stock.warehouse"].search([("company_id", "=", cls.company.id)], limit=1)
        cls.product = cls.env["product.product"].create({
            "name": "Camarón", "is_storable": True, "tracking": "lot", "fabric_trace_movements": True,
        })
        cls.lot = cls.env["stock.lot"].create({
            "name": "CAM-031", "product_id": cls.product.id, "company_id": cls.company.id,
        })
        cls.operator = new_test_user(
            cls.env["res.users"].with_context(no_reset_password=True).env,
            login="nexblo_warehouse_operator", groups="stock.group_stock_user",
        )
        cls.queue = cls.env["connector.fabric.queue"]
        cls.config = {
            "url": "http://127.0.0.1:8765", "channel": "nexblo",
            "token": "sandbox-placeholder", "lotSecret": "a" * 64,
        }

    def _transfer(self, *, incoming, quantities):
        operation = self.warehouse.in_type_id if incoming else self.warehouse.out_type_id
        stock = self.warehouse.lot_stock_id
        source = self.env.ref("stock.stock_location_suppliers") if incoming else stock
        destination = stock if incoming else self.env.ref("stock.stock_location_customers")
        return self.env["stock.picking"].create({
            "picking_type_id": operation.id, "location_id": source.id, "location_dest_id": destination.id,
            "move_ids": [Command.create({
                "product_id": self.product.id, "product_uom_qty": sum(quantities),
                "location_id": source.id, "location_dest_id": destination.id,
                "move_line_ids": [Command.create({
                    "product_id": self.product.id, "product_uom_id": self.product.uom_id.id,
                    "quantity": quantity, "lot_id": self.lot.id, "picked": True,
                    "location_id": source.id, "location_dest_id": destination.id,
                }) for quantity in quantities],
            })],
        })

    def test_receipt_and_dispatch_queue_once_per_lot(self):
        with patch.dict(os.environ, {"NEXBLO_FABRIC_COMPANIES": json.dumps({self.company.id: self.config})}):
            receipt = self._transfer(incoming=True, quantities=[2, 3])
            receipt.with_user(self.operator).button_validate()
            shipment = self._transfer(incoming=False, quantities=[4])
            shipment.with_user(self.operator).button_validate()
            self.assertEqual((receipt.state, shipment.state), ("done", "done"))
            jobs = self.queue.search([("stock_picking_id", "in", (receipt | shipment).ids)])
            self.assertEqual(len(jobs), 2)
            self.assertEqual({job.payload["eventType"] for job in jobs}, {"receipt_recorded", "dispatch_recorded"})
            self.assertEqual(len({job.payload["lotId"] for job in jobs}), 1)
            self.assertTrue(all(job.payload["schemaVersion"] == 2 for job in jobs))
            receipt_job = jobs.filtered(lambda job: job.stock_picking_id == receipt)
            self.assertEqual([line["quantity"] for line in receipt_job.stock_movement_snapshot["lines"]], [2, 3])
            canonical = json.dumps(receipt_job.stock_movement_snapshot, separators=(",", ":"), sort_keys=True).encode()
            self.assertEqual(receipt_job.payload["movementSha256"], hashlib.sha256(canonical).hexdigest())
            self.assertNotIn("CAM-031", json.dumps(receipt_job.payload))
            self.assertNotIn("certificateSha256", receipt_job.payload)
            receipt.with_user(self.operator).button_validate()
            (receipt | shipment).with_user(self.operator)._enqueue_nexblo_movements({self.company.id: self.config})
            self.assertEqual(self.queue.search([("stock_picking_id", "in", (receipt | shipment).ids)]), jobs)

    def test_missing_config_blocks_opted_in_transfer_only(self):
        with patch.dict(os.environ, {"NEXBLO_FABRIC_COMPANIES": "{}"}):
            receipt = self._transfer(incoming=True, quantities=[3])
            with self.assertRaises(UserError), self.env.cr.savepoint():
                receipt.with_user(self.operator).button_validate()
            self.assertNotEqual(receipt.state, "done")
            self.product.fabric_trace_movements = False
            receipt.with_user(self.operator).button_validate()
            self.assertEqual(receipt.state, "done")
            self.assertFalse(self.queue.search([("stock_picking_id", "=", receipt.id)]))

    def test_print_labels_from_validated_transfers_before_fabric_confirmation(self):
        receipt = self._transfer(incoming=True, quantities=[2, 3])
        with self.assertRaises(UserError):
            receipt.action_print_nexblo_lot_labels()
        with patch.dict(os.environ, {"NEXBLO_FABRIC_COMPANIES": json.dumps({self.company.id: self.config})}):
            receipt.with_user(self.operator).button_validate()
            shipment = self._transfer(incoming=False, quantities=[4])
            shipment.with_user(self.operator).button_validate()

        self.assertTrue(receipt.fabric_has_printable_labels)
        with self.assertRaises(AccessError):
            receipt.with_user(self.operator).action_print_nexblo_lot_labels()
        with self.assertRaises(UserError), self.env.cr.savepoint():
            self.lot.action_publish_fabric_qr()

        action = receipt.action_print_nexblo_lot_labels()
        url = self.lot.fabric_public_url
        self.assertIn("/nexblo/lote/", url)
        self.assertEqual(action["context"]["active_ids"], self.lot.ids)
        self.assertEqual(shipment.action_print_nexblo_lot_labels()["context"]["active_ids"], self.lot.ids)
        self.assertEqual(self.lot.fabric_public_url, url)
        self.assertEqual(self.queue.search([("stock_lot_id", "=", self.lot.id)]).mapped("state"), ["queued", "queued"])

        report = self.env["ir.actions.report"]
        html, _ = report._render_qweb_html(action["report_name"], self.lot.ids)
        self.assertIn(b"CAM-031", html)
        self.assertIn(b"QR del historial Nexblo", html)
        with self.assertRaises(AccessError):
            report.with_user(self.operator)._render_qweb_html(action["report_name"], self.lot.ids)

        self.lot.action_revoke_fabric_qr()
        self.assertFalse(self.lot.fabric_public_url)
        shipment.action_print_nexblo_lot_labels()
        self.assertNotEqual(self.lot.fabric_public_url, url)

    def test_auto_print_is_per_operation_and_available_to_warehouse_operator(self):
        report = self.env["ir.actions.report"].with_user(self.operator)
        xmlid = "stock_lot_evidence_fabric.report_nexblo_transfer_labels"
        self.warehouse.out_type_id.write({
            "auto_print_nexblo_labels": True,
            "auto_print_delivery_slip": True,
        })
        with patch.dict(os.environ, {"NEXBLO_FABRIC_COMPANIES": json.dumps({self.company.id: self.config})}):
            receipt = self._transfer(incoming=True, quantities=[3])
            receipt_result = receipt.with_user(self.operator).button_validate()
            self.assertTrue(receipt_result is True)
            self.assertFalse(self.lot.fabric_public_url)
            with self.assertRaises(UserError):
                report._render_qweb_html(xmlid, receipt.ids)

            shipment = self._transfer(incoming=False, quantities=[2])
            with self.assertRaises(AccessError):
                report._render_qweb_html(xmlid, shipment.ids)
            result = shipment.with_user(self.operator).button_validate()
            self.assertEqual(result["tag"], "do_multi_print")
            reports = result["params"]["reports"]
            self.assertIn("stock.report_deliveryslip", [action["report_name"] for action in reports])
            nexblo_action, = [action for action in reports if action["report_name"] == xmlid]
            self.assertEqual(nexblo_action["context"]["active_ids"], shipment.ids)
            url = self.lot.fabric_public_url
            self.assertTrue(url)
            html, _ = report._render_qweb_html(xmlid, shipment.ids)
            self.assertEqual(html.count(b"QR del historial Nexblo"), 1)
            self.assertTrue(shipment.with_user(self.operator).button_validate() is True)
            self.assertEqual(self.lot.fabric_public_url, url)

            self.warehouse.in_type_id.auto_print_nexblo_labels = True
            second_receipt = self._transfer(incoming=True, quantities=[1, 1])
            result = second_receipt.with_user(self.operator).button_validate()
            self.assertEqual(result["params"]["reports"][-1]["report_name"], xmlid)
            html, _ = report._render_qweb_html(xmlid, (shipment | second_receipt).ids)
            self.assertEqual(html.count(b"QR del historial Nexblo"), 1)
            self.assertEqual(self.lot.fabric_public_url, url)

    @mute_logger("odoo.sql_db")
    def test_outbox_rollback_and_database_uniqueness(self):
        with patch.dict(os.environ, {"NEXBLO_FABRIC_COMPANIES": json.dumps({self.company.id: self.config})}):
            receipt = self._transfer(incoming=True, quantities=[2])
            with self.assertRaises(RuntimeError), self.env.cr.savepoint():
                receipt.with_user(self.operator).button_validate()
                self.assertTrue(self.queue.search([("stock_picking_id", "=", receipt.id)]))
                raise RuntimeError("rollback after validation")
            self.assertNotEqual(receipt.state, "done")
            self.assertFalse(self.queue.search([("stock_picking_id", "=", receipt.id)]))
            receipt.with_user(self.operator).button_validate()
            job = self.queue.search([("stock_picking_id", "=", receipt.id)])
            with self.assertRaises(UniqueViolation), self.env.cr.savepoint():
                job.copy({"event_uuid": "different-id-same-transfer"})
