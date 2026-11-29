import json
import os
from unittest.mock import patch

from lxml import html

from odoo import fields
from odoo.fields import Command
from odoo.tests import HttpCase, tagged


@tagged("post_install", "-at_install")
class TestReceiptQuality(HttpCase):
    def test_receipt_anchors_private_quality_evidence(self):
        company = self.env.company
        warehouse = self.env["stock.warehouse"].search([("company_id", "=", company.id)], limit=1)
        product = self.env["product.product"].create({
            "name": "Camarón interno", "tracking": "lot", "is_storable": True, "fabric_trace_movements": True,
        })
        lot = self.env["stock.lot"].create({"name": "CAM-CALIDAD-PRIVADO", "product_id": product.id, "company_id": company.id})
        points = self.env["quality.point"]
        for kind, test_type in (("temperature", "measure"), ("inspection", "passfail")):
            points |= self.env["quality.point"].create({
                "company_id": company.id, "picking_type_ids": [Command.link(warehouse.in_type_id.id)],
                "product_ids": [Command.link(product.id)], "measure_on": "move_line",
                "test_type_id": self.env["quality.point.test_type"].search([("technical_name", "=", test_type)], limit=1).id,
                "norm_unit": "°C" if kind == "temperature" else False,
                "tolerance_min": 0, "tolerance_max": 5, "nexblo_receipt_evidence": kind,
            })
        source = self.env.ref("stock.stock_location_suppliers")
        destination = warehouse.lot_stock_id
        picking = self.env["stock.picking"].create({
            "picking_type_id": warehouse.in_type_id.id, "location_id": source.id, "location_dest_id": destination.id,
            "move_ids": [Command.create({
                "product_id": product.id, "product_uom_qty": 1, "location_id": source.id, "location_dest_id": destination.id,
            })],
        })
        picking.action_confirm()
        line = self.env["stock.move.line"].create({
            "move_id": picking.move_ids.id, "picking_id": picking.id,
            "product_id": product.id, "product_uom_id": product.uom_id.id, "quantity": 1,
            "lot_id": lot.id, "picked": True, "location_id": source.id, "location_dest_id": destination.id,
        })
        checks = self.env["quality.check"].search([("move_line_id", "=", line.id)])
        for point in points - checks.point_id:
            checks |= self.env["quality.check"].create(line._get_check_values(point))
        temperature = checks.filtered(lambda check: check.point_id.nexblo_receipt_evidence == "temperature")
        inspection = checks.filtered(lambda check: check.point_id.nexblo_receipt_evidence == "inspection")
        temperature.measure = 2.75
        temperature.do_measure()
        inspection.write({"quality_state": "fail", "user_id": self.env.uid, "control_date": fields.Datetime.now()})
        config = json.dumps({company.id: {
            "url": "http://127.0.0.1:8765", "token": "test", "channel": "nexblo", "lotSecret": "a" * 64,
        }})
        with patch.dict(os.environ, {"NEXBLO_FABRIC_COMPANIES": config}):
            picking.button_validate()
            picking._enqueue_nexblo_transfer_quality()
        self.assertEqual(picking.state, "done")
        jobs = self.env["connector.fabric.queue"].search([("quality_check_id", "in", checks.ids)])
        self.assertEqual(len(jobs), 2)
        temperature_job = jobs.filtered(lambda job: job.quality_check_id == temperature)
        inspection_job = jobs - temperature_job
        self.assertEqual(temperature_job.quality_evidence["temperatureC"], "2.75")
        self.assertEqual(inspection_job.quality_evidence["result"], "fail")
        for job in jobs:
            self.assertEqual(set(job.payload), {"schemaVersion", "eventId", "eventType", "lotId", "recordedAt", "qualitySha256"})
            self.assertTrue(job._verify_public_fabric_evidence())
            job.write({"state": "valid", "tx_id": "f" * 64, "block_number": "12"})
        lot.action_publish_fabric_qr()
        path = "/nexblo/lote/" + lot.fabric_public_url.rsplit("/", 1)[-1]
        customer = self.env.ref("stock.stock_location_customers")
        point = points.filtered(lambda item: item.nexblo_receipt_evidence == "temperature")
        point.picking_type_ids = [Command.link(warehouse.out_type_id.id)]
        shipment = self.env["stock.picking"].create({
            "picking_type_id": warehouse.out_type_id.id, "location_id": destination.id, "location_dest_id": customer.id,
            "move_ids": [Command.create({
                "product_id": product.id, "product_uom_qty": 1,
                "location_id": destination.id, "location_dest_id": customer.id,
            })],
        })
        shipment.action_confirm()
        shipped_line = shipment.move_line_ids.filtered(lambda item: item.lot_id == lot)
        if not shipped_line:
            shipped_line = self.env["stock.move.line"].create({
                "move_id": shipment.move_ids.id, "picking_id": shipment.id,
                "product_id": product.id, "product_uom_id": product.uom_id.id, "quantity": 1,
                "lot_id": lot.id, "location_id": destination.id, "location_dest_id": customer.id,
            })
        shipped_line.picked = True
        dispatch_check = self.env["quality.check"].search([("move_line_id", "=", shipped_line.id), ("point_id", "=", point.id)])
        if not dispatch_check:
            dispatch_check = self.env["quality.check"].create(shipped_line._get_check_values(point))
        dispatch_check.measure = 3.25
        dispatch_check.do_measure()
        with patch.dict(os.environ, {"NEXBLO_FABRIC_COMPANIES": config}):
            shipment.button_validate()
            shipment._enqueue_nexblo_transfer_quality()
        self.assertEqual(shipment.state, "done")
        dispatch_job, = self.env["connector.fabric.queue"].search([("quality_check_id", "=", dispatch_check.id)])
        self.assertEqual(dispatch_job.payload["eventType"], "dispatch_temperature_recorded")
        self.assertEqual(dispatch_job.payload["lotId"], temperature_job.payload["lotId"])
        self.assertEqual(dispatch_job.quality_evidence["temperatureC"], "3.25")
        dispatch_job.write({"state": "valid", "tx_id": "d" * 64, "block_number": "13"})
        page = self.url_open(path)
        self.assertIn("Control de temperatura en recepción", page.text)
        self.assertIn("Inspección de recepción", page.text)
        self.assertIn("Control de temperatura en despacho", page.text)
        for private in (lot.name, "2.75", "3.25", temperature_job.quality_evidence["nonce"]):
            self.assertNotIn(private, page.text)
        csrf = html.fromstring(page.content).xpath("//input[@name='csrf_token']/@value")[0]
        receipt = {
            "transactionId": temperature_job.tx_id, "code": 0, "blockNumber": "12",
            "successful": True, "event": temperature_job.payload,
        }
        with patch.object(type(jobs), "_gateway_call", return_value=receipt):
            verify = {"csrf_token": csrf, "event": temperature_job.event_uuid}
            self.assertIn("Verificado en Fabric", self.url_open(path, data=verify).text)
            temperature_job.quality_evidence = {**temperature_job.quality_evidence, "temperatureC": "3.5"}
            self.assertIn("no coincide con el registro", self.url_open(path, data=verify).text)
        with patch.object(type(jobs), "_gateway_call", return_value={
            "transactionId": dispatch_job.tx_id, "code": 0, "blockNumber": "13",
            "successful": True, "event": dispatch_job.payload,
        }):
            result = self.url_open(path, data={"csrf_token": csrf, "event": dispatch_job.event_uuid})
            self.assertIn("Verificado en Fabric", result.text)
            self.assertNotIn("3.25", result.text)
