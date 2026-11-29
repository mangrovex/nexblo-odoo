import uuid
from unittest.mock import patch

from lxml import html

from odoo.exceptions import UserError
from odoo.tests import Form, HttpCase, tagged


@tagged("post_install", "-at_install")
class TestPublicNexbloGenealogy(HttpCase):
    def test_qr_shows_only_opaque_origins_and_verifies_them(self):
        company = self.env.company
        product = self.env["product.product"].create({"name": "Producto privado", "tracking": "lot", "is_storable": True})
        lot, foreign_lot = self.env["stock.lot"].create([
            {"name": name, "product_id": product.id, "company_id": company.id}
            for name in ("PRIVATE-OUTPUT", "PRIVATE-OTHER")
        ])
        with Form(self.env["mrp.production"]) as form:
            form.product_id = product
            form.product_qty = 1
        order = form.record
        queue = self.env["connector.fabric.queue"]

        def make_job(output, state):
            event_id = str(uuid.uuid4())
            return queue.create({
                "company_id": company.id, "mrp_production_id": order.id, "stock_lot_id": output.id,
                "event_uuid": event_id, "channel": "private-channel", "state": state,
                "validation_code": 11 if state == "invalid" else 0, "tx_id": "a" * 64, "block_number": "4",
                "payload": {
                    "schemaVersion": 3, "eventType": "transformation_recorded", "eventId": event_id,
                    "lotId": "d" * 64, "inputLotIds": ["b" * 64, "c" * 64], "recordedAt": "2026-11-28T18:00:00Z",
                },
            })

        pending = make_job(lot, "queued")
        with self.assertRaises(UserError):
            lot.action_publish_fabric_qr()
        pending.write({"state": "valid"})
        foreign = make_job(foreign_lot, "valid")
        lot.action_publish_fabric_qr()
        path = "/nexblo/lote/" + lot.fabric_public_url.rsplit("/", 1)[-1]
        page = self.url_open(path)
        self.assertEqual(page.status_code, 200)
        document = html.fromstring(page.content)
        aliases = document.xpath("//ul/li/code/text()")
        self.assertEqual(len(set(aliases)), 2)
        self.assertIn("Transformación", page.text)
        for protected in (lot.name, product.name, order.name, pending.tx_id, foreign.event_uuid,
                          pending.payload["lotId"], *pending.payload["inputLotIds"]):
            self.assertNotIn(protected, page.text)
        csrf = document.xpath("//input[@name='csrf_token']/@value")[0]
        receipt = {
            "transactionId": pending.tx_id, "successful": True, "code": 0, "blockNumber": "4",
            "event": {**pending.payload, "issuer": "Org1MSP"},
        }
        with patch.object(type(queue), "_gateway_call", return_value=receipt) as gateway:
            blocked = self.url_open(path, data={"csrf_token": csrf, "event": foreign.event_uuid})
            self.assertEqual(blocked.status_code, 404)
            gateway.assert_not_called()
            verified = self.url_open(path, data={"csrf_token": csrf, "event": pending.event_uuid})
            self.assertIn("Los lotes de origen y el recibo coinciden con el ledger", verified.text)
            self.assertEqual(aliases, html.fromstring(verified.content).xpath("//ul/li/code/text()"))
        receipt["event"]["inputLotIds"] = ["e" * 64]
        with patch.object(type(queue), "_gateway_call", return_value=receipt):
            mismatch = self.url_open(path, data={"csrf_token": csrf, "event": pending.event_uuid})
            self.assertIn("no coincide con el registro", mismatch.text)
