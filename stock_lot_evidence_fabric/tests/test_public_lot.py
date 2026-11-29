import base64
import json
import os
import uuid
from unittest.mock import patch

from lxml import html

from odoo.exceptions import AccessError, UserError
from odoo.tests import HttpCase, new_test_user, tagged

from odoo.addons.connector_fabric_gateway.models.fabric_queue import GatewayUnavailable


@tagged("post_install", "-at_install")
class TestPublicLot(HttpCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.company = cls.env.company
        users_env = cls.env["res.users"].with_context(no_reset_password=True).env
        cls.manager = new_test_user(users_env, login="qr_inventory_manager", groups="stock.group_stock_manager")
        cls.operator = new_test_user(users_env, login="qr_inventory_operator", groups="stock.group_stock_user")
        cls.queue = cls.env["connector.fabric.queue"]
        cls.product = cls.env["product.product"].create({"name": "Producto confidencial QR", "tracking": "lot", "is_storable": True})
        cls.lot = cls._make_lot("PRIVATE-CAM-031")
        cls.other_lot = cls._make_lot("PRIVATE-OTHER-LOT")
        warehouse = cls.env["stock.warehouse"].search([("company_id", "=", cls.company.id)], limit=1)
        cls.picking_type = warehouse.in_type_id

    @classmethod
    def _make_lot(cls, name):
        return cls.env["stock.lot"].create({"name": name, "product_id": cls.product.id, "company_id": cls.company.id})

    def _job(self, lot, state, block):
        event_id = str(uuid.uuid4())
        picking = self.env["stock.picking"].create({
            "picking_type_id": self.picking_type.id,
            "location_id": self.picking_type.default_location_src_id.id,
            "location_dest_id": self.picking_type.default_location_dest_id.id,
            "origin": "PRIVATE-ORDER",
        })

        return self.queue.create({
            "event_uuid": event_id, "company_id": self.company.id, "channel": "private-channel",
            "stock_lot_id": lot.id, "stock_picking_id": picking.id,
            "state": state, "tx_id": "a" * 64, "block_number": block, "validation_code": 0 if state == "valid" else 11,
            "payload": {
                "schemaVersion": 2, "eventId": event_id, "eventType": "receipt_recorded",
                "lotId": "b" * 64, "recordedAt": "2026-11-28T12:00:00Z", "movementSha256": "c" * 64,
            },
        })

    def test_public_certificate_status_and_idempotent_revocation(self):
        config = {self.company.id: {
            "url": "http://127.0.0.1:8765", "token": "test", "channel": "nexblo", "lotSecret": "a" * 64,
        }}
        evidence = self.env["stock.lot.evidence"].with_user(self.manager)
        cases = (("2099-02-01", "Certificado vigente"), ("2000-02-01", "Certificado vencido"),
                 (False, "Certificado sin fecha de vigencia registrada"))
        with patch.dict(os.environ, {"NEXBLO_FABRIC_COMPANIES": json.dumps(config)}):
            certificates = evidence.create([{
                "lot_id": self.lot.id, "certificate_valid_until": date, "document_name": "privado.pdf",
                "document": base64.b64encode(f"%PDF-1.4\n%{index}\n%%EOF".encode()),
            } for index, (date, _label) in enumerate(cases)])
        jobs = certificates._fabric_jobs_by_evidence()
        for certificate in certificates:
            jobs[certificate.id].write({"state": "valid", "tx_id": "a" * 64, "block_number": "4"})
        lot = self.lot.with_user(self.manager)
        lot.action_publish_fabric_qr()
        path = lot.fabric_public_url.split("/nexblo/lote/")[-1]
        path = "/nexblo/lote/" + path
        page = self.url_open(path)
        csrf = html.fromstring(page.content).xpath("//input[@name='csrf_token']/@value")[0]
        for cert, (expiry, label) in zip(certificates, cases):
            job = jobs[cert.id]
            proof = {
                "transactionId": job.tx_id, "code": 0, "successful": True, "blockNumber": "4", "event": job.payload,
                "certificateStatus": {"validUntil": expiry or None, "revoked": False},
            }
            with patch.object(type(job), "_gateway_call", return_value=proof):
                response = self.url_open(path, data={"event": job.event_uuid, "csrf_token": csrf})
                self.assertIn(label, response.text)
                self.assertNotIn(cert.document_name, response.text)
                self.assertNotIn(cert.sha256, response.text)
        cert = certificates[0]
        cert.action_revoke_fabric_certificate()
        cert.action_revoke_fabric_certificate()
        revocation, = self.queue.search([("certificate_revocation_id", "=", cert.id)])
        self.assertEqual(revocation.payload["certificateEventId"], cert.event_uuid)
        job = jobs[cert.id]
        proof = {
            "transactionId": job.tx_id, "code": 0, "successful": True, "blockNumber": "4", "event": job.payload,
            "certificateStatus": {"validUntil": "2099-02-01", "revoked": True},
        }
        with patch.object(type(job), "_gateway_call", return_value=proof):
            response = self.url_open(path, data={"event": job.event_uuid, "csrf_token": csrf})
            self.assertIn("Certificado revocado", response.text)
            self.assertNotIn(revocation.event_uuid, response.text)
    def test_publication_requires_manager_and_valid_movement(self):
        with self.assertRaises(AccessError):
            self.lot.with_user(self.operator).action_publish_fabric_qr()
        with self.assertRaises(UserError):
            self.lot.with_user(self.manager).action_publish_fabric_qr()
        self._job(self.lot, "valid", "12")
        lot = self.lot.with_user(self.manager)
        lot.action_publish_fabric_qr()
        url = lot.fabric_public_url
        self.assertRegex(url, r"/nexblo/lote/[a-f0-9]{64}$")
        self.assertTrue(base64.b64decode(lot.fabric_public_qr).startswith(b"\x89PNG\r\n\x1a\n"))
        lot.action_publish_fabric_qr()
        self.assertEqual(lot.fabric_public_url, url)

    def test_portal_only_exposes_published_confirmed_events_and_checks_live(self):
        confirmed = self._job(self.lot, "valid", "12")
        invalid = self._job(self.lot, "invalid", "99")
        foreign = self._job(self.other_lot, "valid", "98")
        lot = self.lot.with_user(self.manager)
        lot.action_publish_fabric_qr()
        path = "/nexblo/lote/" + lot.fabric_public_url.rsplit("/", 1)[-1]
        page = self.url_open(path)
        self.assertEqual(page.status_code, 200)
        self.assertEqual(page.headers["Referrer-Policy"], "no-referrer")
        self.assertIn("no-store", page.headers["Cache-Control"])
        self.assertIn("Bloque 12", page.text)
        for private in (lot.name, lot.product_id.name, "PRIVATE-ORDER", "private-channel",
                        invalid.event_uuid, foreign.event_uuid, confirmed.tx_id, confirmed.payload["lotId"]):
            self.assertNotIn(private, page.text)
        csrf = html.fromstring(page.content).xpath("//input[@name='csrf_token']/@value")[0]
        receipt = {
            "transactionId": confirmed.tx_id, "code": 0, "blockNumber": "12", "successful": True,
            "event": {**confirmed.payload, "issuer": "Org1MSP"},
        }
        with patch.object(type(confirmed), "_gateway_call", return_value=receipt) as gateway:
            for hidden_event in (invalid, foreign):
                blocked = self.url_open(path, data={"event": hidden_event.event_uuid, "csrf_token": csrf})
                self.assertEqual(blocked.status_code, 404)
            gateway.assert_not_called()
            result = self.url_open(path, data={"event": confirmed.event_uuid, "csrf_token": csrf})
            self.assertIn("Verificado en Fabric", result.text)
            gateway.assert_called_once_with("verify", {"eventId": confirmed.event_uuid, "transactionId": confirmed.tx_id})
        with patch.object(type(confirmed), "_gateway_call", return_value={**receipt, "blockNumber": "13"}):
            wrong = self.url_open(path, data={"event": confirmed.event_uuid, "csrf_token": csrf})
            self.assertIn("no coincide con el registro", wrong.text)
        with patch.object(type(confirmed), "_gateway_call", side_effect=GatewayUnavailable("timeout")):
            unavailable = self.url_open(path, data={"event": confirmed.event_uuid, "csrf_token": csrf})
            self.assertIn("no está disponible para verificar", unavailable.text)
        lot.action_revoke_fabric_qr()
        self.assertFalse(lot.fabric_public_url)
        self.assertEqual(self.url_open(path).status_code, 404)
        lot.action_publish_fabric_qr()
        self.assertNotEqual(lot.fabric_public_url.rsplit("/", 1)[-1], path.rsplit("/", 1)[-1])
