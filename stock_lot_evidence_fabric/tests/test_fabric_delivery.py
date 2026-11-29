import base64
import json
import os
from unittest.mock import patch

from odoo.exceptions import AccessError
from odoo.tests import TransactionCase, new_test_user

from odoo.addons.connector_fabric_gateway.models.fabric_queue import GatewayUnavailable


class TestFabricDelivery(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        company = cls.env.company
        cls.manager = new_test_user(
            cls.env["res.users"].with_context(no_reset_password=True).env,
            login="fabric_inventory_manager", groups="stock.group_stock_manager",
        )
        product = cls.env["product.product"].create({"name": "Camarón", "is_storable": True, "tracking": "lot"})
        cls.lot = cls.env["stock.lot"].create({"name": "CAM-031", "product_id": product.id, "company_id": company.id})
        cls.config = json.dumps({
            str(company.id): {
                "url": "http://127.0.0.1:8765", "channel": "traceability",
                "token": "not-a-real-credential-for-tests", "lotSecret": "a" * 64,
            },
        })
        cls.evidence_model = cls.env["stock.lot.evidence"].with_user(cls.manager)
        cls.queue = cls.env["connector.fabric.queue"].sudo()

    def _create_evidence(self):
        return self.evidence_model.create({
            "lot_id": self.lot.id,
            "document": base64.b64encode(b"%PDF-1.4\n% integration test fixture\n%%EOF\n"),
        })

    def _prepare(self, job):
        with patch.object(type(job), "_gateway_call", return_value={
            "transactionId": "a" * 64, "envelope": "YWJj", "seal": "b" * 64,
        }) as request:
            job._process_stage()
            request.assert_called_once_with("prepare", {"event": job.payload})
        self.assertEqual(job.state, "prepared")

    def test_outbox_rollback_and_privacy(self):
        with patch.dict(os.environ, {"NEXBLO_FABRIC_COMPANIES": self.config}):
            evidence = self._create_evidence()
            job = self.queue.search([("stock_evidence_id", "=", evidence.id)])
            self.assertEqual(evidence.fabric_state, "queued")
            self.assertEqual(set(job.payload), {
                "schemaVersion", "eventId", "eventType", "lotId", "recordedAt", "certificateSha256",
            })
            self.assertNotIn("CAM-031", json.dumps(job.payload))
            self.assertRegex(job.payload["lotId"], "^[0-9a-f]{64}$")
            with self.assertRaises(AccessError):
                job.with_user(self.manager).sudo(False).read(["envelope"])
            with self.assertRaises(RuntimeError), self.env.cr.savepoint():
                evidence = self.evidence_model.create({
                    "lot_id": self.lot.id,
                    "document": base64.b64encode(b"%PDF-1.4\n% rollback fixture\n%%EOF\n"),
                })
                self.assertTrue(self.queue.search([("stock_evidence_id", "=", evidence.id)]))
                raise RuntimeError("intentional rollback")
            self.assertEqual(self.queue.search_count([("company_id", "=", self.lot.company_id.id)]), 1)

    def test_retry_reuses_transaction_and_validates_receipt(self):
        with patch.dict(os.environ, {"NEXBLO_FABRIC_COMPANIES": self.config}):
            evidence = self._create_evidence()
        job = self.queue.search([("stock_evidence_id", "=", evidence.id)])
        self._prepare(job)
        with patch.object(type(job), "_gateway_call", side_effect=GatewayUnavailable("timeout")) as request:
            job._process_stage()
            request.assert_called_once_with("deliver", {"transactionId": "a" * 64, "envelope": "YWJj", "seal": "b" * 64})
        self.assertEqual(job.state, "prepared")
        self.assertEqual(job.attempt_count, 1)
        self.assertGreater(job.next_attempt_at, job.create_date)
        with patch.object(type(job), "_gateway_call", return_value={
            "transactionId": "c" * 64, "blockNumber": "15", "code": 0, "successful": True,
        }):
            job._process_stage()
        self.assertEqual(job.state, "prepared")
        with patch.object(type(job), "_gateway_call", return_value={
            "transactionId": "a" * 64, "blockNumber": "15", "code": 0, "successful": True,
        }) as request:
            job._process_stage()
            request.assert_called_once_with("deliver", {"transactionId": "a" * 64, "envelope": "YWJj", "seal": "b" * 64})
        self.assertEqual(evidence.fabric_state, "valid")
        self.assertEqual(evidence.fabric_block, "15")
        self.assertFalse(job.envelope)

    def test_invalid_and_exhausted_remain_distinct(self):
        with patch.dict(os.environ, {"NEXBLO_FABRIC_COMPANIES": self.config}):
            evidence = self._create_evidence()
        job = self.queue.search([("stock_evidence_id", "=", evidence.id)])
        self._prepare(job)
        with patch.object(type(job), "_gateway_call", side_effect=GatewayUnavailable("timeout")):
            job.attempt_count = 7
            job._process_stage()
        self.assertEqual(evidence.fabric_state, "failed")
        evidence.action_queue_fabric_evidence()
        self.assertEqual(job.state, "prepared")
        with patch.object(type(job), "_gateway_call", return_value={
            "transactionId": "a" * 64, "blockNumber": "16", "code": 11, "successful": False,
        }):
            job._process_stage()
        self.assertEqual(evidence.fabric_state, "invalid")
        self.assertEqual(evidence.fabric_validation_code, 11)
