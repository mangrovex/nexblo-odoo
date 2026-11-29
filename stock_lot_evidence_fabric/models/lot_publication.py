import base64
import io
import secrets

from PIL import Image, ImageOps
from reportlab.graphics import renderSVG
from reportlab.graphics.barcode import createBarcodeDrawing
from reportlab.graphics.barcode.qrencoder import QRCode, QRErrorCorrectLevel

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, UserError


def qr_png(value):
    qr = QRCode(None, QRErrorCorrectLevel.M)
    qr.addData(value)
    qr.make()
    size = qr.getModuleCount()
    matrix = Image.new("L", (size, size))
    matrix.putdata([0 if dark else 255 for row in qr.modules for dark in row])
    matrix = ImageOps.expand(matrix, border=4, fill=255)
    image = matrix.resize((matrix.width * 6, matrix.height * 6), Image.Resampling.NEAREST)
    output = io.BytesIO()
    image.save(output, format="PNG")
    return base64.b64encode(output.getvalue())


class StockLotFabricPublication(models.Model):
    _name = "stock.lot.fabric.publication"
    _description = "Publicación QR de un lote Nexblo"
    _rec_name = "lot_id"
    _check_company_auto = True

    lot_id = fields.Many2one("stock.lot", required=True, check_company=True, ondelete="cascade")
    company_id = fields.Many2one("res.company", required=True, ondelete="restrict", index=True)
    token = fields.Char(required=True, copy=False, groups="base.group_system")

    _unique_lot = models.Constraint("UNIQUE(lot_id)", "El lote ya tiene un enlace publicado.")
    _unique_token = models.Constraint("UNIQUE(token)", "El enlace debe ser único.")

    def _confirmed_jobs_domain(self):
        self.ensure_one()
        return self.lot_id._confirmed_fabric_public_jobs_domain()


class StockLot(models.Model):
    _inherit = "stock.lot"

    def _public_fabric_job_source_domain(self):
        return fields.Domain("stock_picking_id", "!=", False)

    def _confirmed_fabric_jobs_domain(self):
        self.ensure_one()
        return fields.Domain([
            ("company_id", "=", self.company_id.id),
            ("state", "=", "valid"),
            ("validation_code", "=", 0),
            ("tx_id", "!=", False),
            ("block_number", "!=", False),
        ])

    def _confirmed_fabric_public_jobs_domain(self):
        movement = fields.Domain("stock_lot_id", "=", self.id) & self._public_fabric_job_source_domain()
        certificate = fields.Domain([
            ("stock_evidence_id.lot_id", "=", self.id),
            ("stock_evidence_id.fabric_event_type", "=", "quality_certificate_recorded"),
        ])
        return self._confirmed_fabric_jobs_domain() & (movement | certificate)

    def _public_fabric_origin_jobs(self):
        return self.env["connector.fabric.queue"]

    fabric_publication_ids = fields.One2many(
        "stock.lot.fabric.publication", "lot_id", groups="base.group_system",
    )
    fabric_public_url = fields.Char(
        string="Enlace público Nexblo", compute="_compute_fabric_public_url", groups="stock.group_stock_manager",
    )
    fabric_public_qr = fields.Binary(
        string="QR Nexblo", compute="_compute_fabric_public_qr", groups="stock.group_stock_manager",
    )

    @api.depends("fabric_publication_ids.token", "company_id")
    def _compute_fabric_public_url(self):
        self.check_access("read")
        publications_sudo = self.env["stock.lot.fabric.publication"].sudo().search([
            ("lot_id", "in", self.ids), ("company_id", "in", self.env.companies.ids),
        ])
        tokens = {(item.lot_id.id, item.company_id.id): item.token for item in publications_sudo}
        base = self[:1].get_base_url()
        for lot in self:
            token = tokens.get((lot.id, lot.company_id.id))
            lot.fabric_public_url = f"{base.rstrip('/')}/nexblo/lote/{token}" if token and base else False

    @api.depends("fabric_public_url")
    def _compute_fabric_public_qr(self):
        for lot in self:
            lot.fabric_public_qr = qr_png(lot.fabric_public_url) if lot.fabric_public_url else False

    def _lock_fabric_publication(self, *, automatic=False):
        self.ensure_one()
        if not automatic and not self.env.user.has_group("stock.group_stock_manager"):
            raise AccessError(_("Solo los responsables de Inventario pueden administrar el QR del lote."))
        self.check_access("read" if automatic else "write")
        if automatic:
            self.lock_for_update(allow_referencing=True)
        elif not self.try_lock_for_update():
            raise UserError(_("El lote está ocupado. Intenta nuevamente."))
        return self.env["stock.lot.fabric.publication"].sudo().search([("lot_id", "=", self.id)], limit=1)

    def action_publish_fabric_qr(self):
        self._publish_fabric_qr()
        return {"type": "ir.actions.client", "tag": "reload"}

    def _publish_fabric_qr(self, *, validated_movement=False, automatic=False):
        existing_sudo = self._lock_fabric_publication(automatic=automatic)
        if not self.company_id or self.company_id not in self.env.companies or self.product_id.tracking != "lot":
            raise UserError(_("Selecciona un lote con seguimiento y compañía activa."))
        if not existing_sudo or existing_sudo.company_id != self.company_id:
            values = {"lot_id": self.id, "company_id": self.company_id.id, "token": secrets.token_hex(32)}
            if not validated_movement and not self.env["connector.fabric.queue"].sudo().search_count(
                self._confirmed_fabric_public_jobs_domain(), limit=1,
            ):
                raise UserError(_("El lote necesita al menos un evento confirmado en Fabric antes de publicar el QR."))
            if existing_sudo:
                existing_sudo.write(values)
            else:
                self.env["stock.lot.fabric.publication"].sudo().create(values)

    def action_revoke_fabric_qr(self):
        publication_sudo = self._lock_fabric_publication()
        publication_sudo.unlink()
        return {"type": "ir.actions.client", "tag": "reload"}


class NexbloLotLabelReport(models.AbstractModel):
    _name = "report.stock_lot_evidence_fabric.report_nexblo_lot_label"
    _description = "Etiquetas de lote Nexblo"

    def _get_report_values(self, docids, data=None):
        if not self.env.user.has_group("stock.group_stock_manager"):
            raise AccessError(_("Solo los responsables de Inventario pueden imprimir etiquetas Nexblo."))
        lots = self.env["stock.lot"].browse(docids)
        lots.check_access("read")
        return self._get_label_values(lots)

    def _get_label_values(self, lots):
        lots = lots.filtered("fabric_public_qr")
        barcodes = {}
        for lot in lots:
            if lot.name.isascii() and lot.name.isprintable():
                drawing = createBarcodeDrawing("Code128", value=lot.name, barHeight=16)
                barcodes[lot.id] = base64.b64encode(renderSVG.drawToString(drawing).encode())
        return {"docs": lots, "barcodes": barcodes}


class NexbloTransferLabelsReport(models.AbstractModel):
    _name = "report.stock_lot_evidence_fabric.report_nexblo_transfer_labels"
    _inherit = "report.stock_lot_evidence_fabric.report_nexblo_lot_label"
    _description = "Etiquetas Nexblo de una transferencia"

    def _get_report_values(self, docids, data=None):
        pickings = self.env["stock.picking"].browse(docids)
        lots = pickings._nexblo_published_label_lots()
        if log_ids := self.env.context.get("nexblo_print_log_ids"):
            logs = self.env["stock.nexblo.label.print.log"].browse(log_ids)
            logs.check_access("read")
            lots_by_picking = pickings._nexblo_label_lots_by_picking()
            for log in logs:
                picking_lots = lots_by_picking.get(log.picking_id)
                if not picking_lots or log.sudo().qr_fingerprint != log.picking_id._nexblo_label_qr_fingerprint(picking_lots):
                    raise UserError(_("El QR o los lotes cambiaron desde la solicitud de impresión."))
        # The picking helper checks the user's access to these lots before allowing their QR to be rendered.
        return self._get_label_values(lots.sudo())
