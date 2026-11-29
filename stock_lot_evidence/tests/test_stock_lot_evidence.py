import base64
import hashlib
import json

from psycopg2.errors import UniqueViolation

from odoo.exceptions import AccessError, ValidationError
from odoo.tests import Form, TransactionCase, new_test_user
from odoo.tools import mute_logger


class TestStockLotEvidence(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.company = cls.env.company
        users_env = cls.env["res.users"].with_context(no_reset_password=True).env
        cls.manager = new_test_user(users_env, login="nexblo_manager", groups="stock.group_stock_manager")
        cls.operator = new_test_user(users_env, login="nexblo_operator", groups="stock.group_stock_user")
        cls.product = cls.env["product.product"].create({
            "name": "Camarón",
            "is_storable": True,
            "tracking": "lot",
        })
        cls.lot = cls.env["stock.lot"].create({
            "name": "CAM-031",
            "product_id": cls.product.id,
            "company_id": cls.company.id,
        })
        cls.evidence = cls.env["stock.lot.evidence"].with_user(cls.manager)
        cls.pdf = b"%PDF-1.4\n% Test fixture\n%%EOF\n"

    def test_create_from_lot_action_and_form(self):
        action = self.lot.with_user(self.manager).action_open_nexblo_evidence()
        evidence_form = Form(self.evidence.with_context(action["context"]))
        evidence_form.document = base64.b64encode(self.pdf)
        evidence = evidence_form.save()
        payload = json.loads(evidence.event_json)
        self.assertEqual(payload["lot"], "CAM-031")
        self.assertEqual(payload["eventId"], evidence.event_uuid)
        self.assertEqual(payload["certificateSha256"], hashlib.sha256(self.pdf).hexdigest())
        self.assertNotIn("document", payload)
        self.lot.name = "CAM-031-RENAMED"
        self.assertEqual(json.loads(evidence.event_json)["lot"], "CAM-031")
        with self.assertRaises(AccessError):
            evidence.write({"sha256": "other"})
        with self.assertRaises(AccessError):
            evidence.with_user(self.operator).read(["document"])

    def test_invalid_pdf_and_other_company(self):
        with self.assertRaises(ValidationError):
            self.evidence.create({"lot_id": self.lot.id, "document": base64.b64encode(b"not a PDF")})
        other_company = self.env["res.company"].create({"name": "Nexblo test company"})
        other_lot = self.env["stock.lot"].create({
            "name": "CAM-032",
            "product_id": self.product.id,
            "company_id": other_company.id,
        })
        with self.assertRaises(AccessError):
            self.evidence.create({"lot_id": other_lot.id, "document": base64.b64encode(self.pdf)})

    @mute_logger("odoo.sql_db")
    def test_duplicate_pdf_is_rejected(self):
        values = {"lot_id": self.lot.id, "document": base64.b64encode(self.pdf)}
        self.evidence.create(values)
        with self.assertRaises(UniqueViolation), self.env.cr.savepoint():
            self.evidence.create(values)
