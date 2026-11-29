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

        def make_job(output, state, production=order):
            event_id = str(uuid.uuid4())
            return queue.create({
                "company_id": company.id, "mrp_production_id": production.id, "stock_lot_id": output.id,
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
        event_id = str(uuid.uuid4())
        origin = queue.create({
            "company_id": company.id, "stock_lot_id": foreign_lot.id, "channel": pending.channel,
            "state": "valid", "event_uuid": event_id, "tx_id": "f" * 64, "block_number": "3",
            "payload": {
                "schemaVersion": 2, "eventType": "receipt_recorded", "eventId": event_id,
                "lotId": "b" * 64, "recordedAt": "2026-11-28T17:00:00Z",
            },
        })
        # Supply the ORM candidates here to exercise the public join and POST independently.
        self.patch(type(lot), "_public_fabric_origin_jobs", lambda self: origin | foreign)
        lot.action_publish_fabric_qr()
        path = "/nexblo/lote/" + lot.fabric_public_url.rsplit("/", 1)[-1]
        page = self.url_open(path)
        self.assertEqual(page.status_code, 200)
        document = html.fromstring(page.content)
        alias_path = "//details[@class='origin']/summary/code/text()"
        aliases = document.xpath(alias_path)
        self.assertEqual(len(set(aliases)), 2)
        self.assertIn("Transformación", page.text)
        for protected in (lot.name, product.name, order.name, pending.tx_id, foreign.event_uuid, origin.event_uuid,
                          origin.tx_id,
                          pending.payload["lotId"], *pending.payload["inputLotIds"]):
            self.assertNotIn(protected, page.text)
        handle, = document.xpath("//input[@name='origin']/@value")
        self.assertIn("Recepción", page.text)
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
            self.assertEqual(aliases, html.fromstring(verified.content).xpath(alias_path))
        origin_receipt = {
            "transactionId": origin.tx_id, "successful": True, "code": 0, "blockNumber": origin.block_number,
            "event": origin.payload,
        }
        origin_form = {"csrf_token": csrf, "event": pending.event_uuid, "origin": handle}
        with patch.object(type(queue), "_gateway_call", side_effect=[receipt, origin_receipt]) as gateway:
            for event, requested_origin in ((pending.event_uuid, origin.event_uuid), (foreign.event_uuid, handle)):
                blocked = self.url_open(path, data={**origin_form, "event": event, "origin": requested_origin})
                self.assertEqual(blocked.status_code, 404)
            gateway.assert_not_called()
            verified = self.url_open(path, data=origin_form)
            self.assertIn("El evento y su vínculo con la transformación coinciden", verified.text)
            self.assertTrue(html.fromstring(verified.content).xpath("//details[@open]"))
            self.assertEqual([call.args[1]["eventId"] for call in gateway.call_args_list], [pending.event_uuid, event_id])
        with patch.object(type(queue), "_gateway_call", side_effect=[receipt, origin_receipt]):
            verified = self.url_open(path, data={"csrf_token": csrf, "verify_all": "1"})
            summary, = html.fromstring(verified.content).xpath("//*[@id='resumen-fabric']")
            self.assertIn("2 de 2", summary.text_content())
            self.assertIn("Recepción", summary.text_content())
            self.assertIn("Sin evidencia de origen disponible", summary.text_content())
            self.assertNotIn(origin.event_uuid, verified.text)

        repeated = make_job(lot, "valid", order.copy())
        repeated_receipt = {**receipt, "event": repeated.payload}
        with patch.object(type(queue), "_gateway_call", side_effect=[repeated_receipt, origin_receipt, receipt]) as gateway:
            verified = self.url_open(path, data={"csrf_token": csrf, "verify_all": "1"})
            summary, = html.fromstring(verified.content).xpath("//*[@id='resumen-fabric']")
            self.assertIn("3 de 3", summary.text_content())
            self.assertEqual(summary.xpath(".//li/strong/text()").count("Recepción"), 1)
            self.assertEqual(gateway.call_count, 3)
        repeated.unlink()

        receipt["event"]["inputLotIds"] = ["e" * 64]
        with patch.object(type(queue), "_gateway_call", return_value=receipt) as gateway:
            mismatch = self.url_open(path, data={"csrf_token": csrf, "event": pending.event_uuid})
            self.assertIn("no coincide con el registro", mismatch.text)
            gateway.reset_mock()
            mismatch = self.url_open(path, data=origin_form)
            self.assertIn("no coincide con el registro", mismatch.text)
            gateway.assert_called_once()
            gateway.reset_mock()
            mismatch = self.url_open(path, data={"csrf_token": csrf, "verify_all": "1"})
            self.assertIn("Vínculo con la transformación sin confirmar", mismatch.text)
            gateway.assert_called_once()
