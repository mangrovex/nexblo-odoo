from markupsafe import Markup

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, MissingError, UserError
from odoo.fields import Domain

from odoo.addons.web.controllers.utils import clean_action


class NexbloLabelPrintLog(models.Model):
    _name = "stock.nexblo.label.print.log"
    _description = "Solicitud de impresión de etiquetas Nexblo"
    _order = "requested_at desc, id desc"

    picking_id = fields.Many2one("stock.picking", required=True, ondelete="cascade", index=True, readonly=True)
    company_id = fields.Many2one(related="picking_id.company_id", store=True, index=True)
    retry_batch_id = fields.Many2one("stock.nexblo.retry.batch", index=True, ondelete="set null", readonly=True)
    picking_type_id = fields.Many2one(
        related="picking_id.picking_type_id", string="Tipo de operación", store=True, index=True,
    )
    failure_manager_id = fields.Many2one(
        related="picking_type_id.nexblo_print_failure_manager_id", string="Responsable",
        store=True, index=True, groups="stock.group_stock_user",
    )
    requested_at = fields.Datetime(string="Fecha", required=True, readonly=True)
    user_id = fields.Many2one("res.users", string="Usuario", ondelete="set null", readonly=True)
    kind = fields.Selection([
        ("automatic", "Impresión al validar"),
        ("manual", "Impresión manual"),
        ("reprint", "Reimpresión"),
    ], string="Acción", required=True, readonly=True)
    printer_name = fields.Char(string="Impresora o destino", required=True, readonly=True)
    lot_names = fields.Char(string="Lotes incluidos", required=True, readonly=True)
    state = fields.Selection([
        ("unknown", "Sin seguimiento"),
        ("pending", "Pendiente"),
        ("pdf", "PDF entregado"),
        ("sent", "Aceptada por IoT"),
        ("printed", "Impresión completada"),
        ("failed", "Fallida"),
    ], string="Estado", required=True, default="unknown", readonly=True)
    failure_reason = fields.Char(string="Motivo del fallo", readonly=True)
    retry_id = fields.Many2one("stock.nexblo.label.print.log", string="Nuevo intento", ondelete="set null", readonly=True)
    qr_fingerprint = fields.Char(readonly=True, groups="base.group_system")

    def action_record_print_outcome(self, outcome):
        failure_reasons = {
            "pdf_error": _("Odoo no pudo generar o descargar el PDF."),
            "iot_prepare": _("Odoo no pudo preparar el documento para IoT."),
            "iot_offline": _("No se pudo comunicar con la impresora o el sistema IoT."),
            "iot_rejected": _("IoT informó un error al procesar el documento."),
            "iot_timeout": _("IoT no confirmó la recepción a tiempo. Comprueba la impresora antes de reintentar."),
        }
        if not isinstance(outcome, str) or (outcome not in ("pdf", "sent") and outcome not in failure_reasons):
            raise UserError(_("Resultado de impresión desconocido."))
        self.check_access("read")
        self.picking_id.check_access("read")
        if any(log.user_id.id != self.env.uid for log in self):
            raise AccessError(_("Solo quien solicitó las etiquetas puede registrar el resultado."))
        self.lock_for_update(allow_referencing=True)
        self.invalidate_recordset(["state"])
        reason = failure_reasons.get(outcome)
        self.filtered(lambda log: log.state == "pending").sudo()._nexblo_set_outcome(
            "failed" if reason else outcome, reason,
        )
        return True

    def _nexblo_set_outcome(self, state, reason=False):
        self.write({"state": state, "failure_reason": reason or False})
        if state == "failed":
            self._nexblo_notify_print_failure()

    def _nexblo_notify_print_failure(self):
        author = self.env.ref("base.partner_root")
        for log in self:
            manager = log.picking_id.picking_type_id._nexblo_print_failure_manager()
            for recipient in log.user_id | manager:
                if not recipient.active or log.company_id not in recipient.company_ids:
                    continue
                view_log = log.with_user(recipient).with_context(allowed_company_ids=log.company_id.ids)
                if view_log.has_access("read") and view_log.picking_id.has_access("read"):
                    log._nexblo_notify_recipient(recipient, author)

    def _nexblo_notify_recipient(self, recipient, author):
        env_lang = self.with_context(lang=recipient.lang).env
        url = f"/mail/view?model={self._name}&res_id={self.id}"
        picking = self.picking_id
        body = Markup('<p>%s</p><p>%s</p><p><a href="%s">%s</a></p>') % (
            env_lang._("Falló una impresión Nexblo de %(transferencia)s.", transferencia=picking.name),
            self.failure_reason, url, env_lang._("Abrir intento fallido"),
        )
        partner = recipient.partner_id
        message = picking._message_create([{
            "model": picking._name,
            "res_id": picking.id,
            "author_id": author.id,
            "body": body,
            "subject": env_lang._("Impresión Nexblo fallida"),
            "message_type": "user_notification",
            "is_internal": True,
            "partner_ids": partner.ids,
        }])
        picking._notify_thread_by_inbox(message, [{"id": partner.id, "uid": recipient.id, "notif": "inbox"}])

    def action_retry_print(self):
        self.ensure_one()
        self.check_access("read")
        self.picking_id.check_access("read")
        self.lock_for_update(allow_referencing=True)
        return self._nexblo_prepare_retry()

    def action_retry_print_batch(self):
        return self._nexblo_retry_batch()

    def _nexblo_retry_batch(self, batch=None):
        if not self.env.user.has_group("stock.group_stock_user"):
            raise AccessError(_("Se necesita acceso a Inventario para reintentar impresiones Nexblo."))
        if not self:
            raise UserError(_("Selecciona al menos una impresión fallida."))
        readable = self.exists()._filtered_access("read")
        locked = readable.try_lock_for_update(allow_referencing=True)
        reports = []
        attempts = []
        skipped = []
        for log in self:
            try:
                if log not in readable:
                    raise AccessError(_("El intento ya no está disponible."))
                if log not in locked:
                    raise UserError(_("Otro proceso está actualizando este intento."))
                with self.env.cr.savepoint():
                    report = clean_action(log._nexblo_prepare_retry(), self.env)
                reports.append(report)
                attempts.append({
                    "id": report["context"]["nexblo_print_log_ids"][0],
                    "transfer": log.picking_id.name,
                    "original": log.id,
                })
            except (AccessError, MissingError):
                skipped.append(_(
                    "Intento #%(attempt)s. El registro ya no está disponible o no tienes acceso.",
                    attempt=log.id,
                ))
            except UserError as error:
                skipped.append(_(
                    "%(transfer)s · Intento #%(attempt)s. %(reason)s",
                    transfer=log.picking_id.name, attempt=log.id, reason=str(error),
                ))

        if batch is None:
            batch = self.env["stock.nexblo.retry.batch"].sudo().create({
                "user_id": self.env.uid,
                "company_ids": [fields.Command.set(readable.company_id.ids)],
            })
        batch.sudo().write({
            "attempts": (batch.sudo().attempts or []) + [
                {"id": entry["id"], "original": entry["original"]} for entry in attempts
            ],
            "omissions": list(dict.fromkeys((batch.sudo().omissions or []) + skipped)),
        })
        self.sudo().browse([entry["id"] for entry in attempts]).retry_batch_id = batch
        return {
            "type": "ir.actions.client",
            "tag": "nexblo_retry_summary",
            "params": {"reports": reports, "attempts": attempts, "skipped": skipped, "batchId": batch.id},
        }

    def _nexblo_prepare_retry(self):
        self.ensure_one()
        self.invalidate_recordset(["state", "retry_id"])
        if self.retry_id:
            raise UserError(_("Ya se inició un nuevo intento para esta impresión."))
        if self.state != "failed":
            raise UserError(_("La impresión ya no está en estado fallido."))
        picking = self.picking_id
        lots = picking._nexblo_published_label_lots()
        if self.sudo().qr_fingerprint != picking._nexblo_label_qr_fingerprint(lots):
            raise UserError(_("El QR o los lotes cambiaron desde la solicitud original. Usa Reimprimir etiquetas Nexblo para crear una solicitud nueva."))
        report = picking._nexblo_reprint_action(lots)
        self.sudo().retry_id = report["context"]["nexblo_print_log_ids"][0]
        return report


class IrRule(models.Model):
    _inherit = "ir.rule"

    @api.model
    def _compute_domain(self, model_name, mode="read"):
        domain = super()._compute_domain(model_name, mode)
        if model_name == "stock.nexblo.label.print.log" and mode == "read":
            # Rule SQL runs in sudo, so include the transfer's rules explicitly.
            picking_domain = super()._compute_domain("stock.picking", "read")
            domain &= Domain("picking_id", "any", picking_domain)
        return domain
