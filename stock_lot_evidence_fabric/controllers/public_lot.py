import re

from odoo import _, http
from odoo.http import request

from odoo.addons.connector_fabric_gateway.models.fabric_queue import GatewayUnavailable


PAGE_SIZE = 20
PUBLIC_HEADERS = {
    "Cache-Control": "private, no-store",
    "Referrer-Policy": "no-referrer",
    "X-Robots-Tag": "noindex, nofollow",
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": "default-src 'none'; style-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'",
}


class PublicFabricLot(http.Controller):
    @http.route("/nexblo/lote/<string:token>", type="http", auth="public", methods=["GET", "POST"], csrf=True, sitemap=False)
    def lot_history(self, token, page="1", **kwargs):
        if not re.fullmatch(r"[a-f0-9]{64}", token):
            return self._not_found()
        publication_sudo = request.env["stock.lot.fabric.publication"].sudo().search([("token", "=", token)], limit=1)
        if not publication_sudo or publication_sudo.lot_id.company_id != publication_sudo.company_id:
            return self._not_found()
        if not isinstance(page, str) or not re.fullmatch(r"[1-9][0-9]{0,3}", page):
            return self._not_found()
        page = int(page)
        jobs_sudo = request.env["connector.fabric.queue"].sudo().search(
            publication_sudo._confirmed_jobs_domain(),
            order="id desc", limit=PAGE_SIZE + 1, offset=(page - 1) * PAGE_SIZE,
        )
        labels = {"receipt_recorded": _("Recepción"), "dispatch_recorded": _("Despacho")}
        visible_sudo = jobs_sudo[:PAGE_SIZE].filtered(lambda job: (
            job.payload.get("schemaVersion") == 2 and job.payload.get("eventType") in labels
        ))
        event_to_verify = request.httprequest.form.get("event") if request.httprequest.method == "POST" else None
        verification = {}
        if event_to_verify is not None:
            job_sudo = visible_sudo.filtered(lambda item: item.event_uuid == event_to_verify)
            if not job_sudo:
                return self._not_found()
            verification[event_to_verify] = self._verify_in_fabric(job_sudo)

        rows = [{
            "event": item.event_uuid,
            "kind": labels[item.payload["eventType"]],
            "day": item.payload["recordedAt"][:10],
            "block": item.block_number,
            "verification": verification.get(item.event_uuid),
        } for item in visible_sudo]
        return request.render("stock_lot_evidence_fabric.public_lot_history", {
            "rows": rows, "page": page, "has_next": len(jobs_sudo) > PAGE_SIZE and page < 9999,
            "lot_url": f"/nexblo/lote/{token}",
        }, headers=PUBLIC_HEADERS)

    @staticmethod
    def _verify_in_fabric(job_sudo):
        try:
            receipt = job_sudo._gateway_call("verify", {
                "eventId": job_sudo.event_uuid, "transactionId": job_sudo.tx_id,
            })
        except GatewayUnavailable:
            return "unavailable"
        payload = job_sudo.payload
        stored = receipt.get("event")
        if (
            receipt.get("transactionId") == job_sudo.tx_id
            and receipt.get("successful") is True
            and type(receipt.get("code")) is int and receipt["code"] == 0
            and receipt.get("blockNumber") == job_sudo.block_number
            and isinstance(stored, dict)
            and {key: stored.get(key) for key in payload} == payload
        ):
            return "verified"
        return "mismatch"

    @staticmethod
    def _not_found():
        return request.make_response(_("Enlace no disponible."), headers=list(PUBLIC_HEADERS.items()), status=404)
