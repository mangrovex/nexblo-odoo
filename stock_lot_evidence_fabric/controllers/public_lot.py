import hmac
import re
import secrets
from datetime import datetime, timezone
from time import monotonic
from urllib.parse import urlsplit

from odoo import _, http, tools
from odoo.http import content_disposition, request

from odoo.addons.connector_fabric_gateway.models.fabric_queue import GatewayUnavailable

from .verification_pdf import render_verification_pdf


PAGE_SIZE = 20
BULK_VERIFY_SECONDS = 20
PDF_SESSION_KEY = "nexblo_verification_summaries"
PDF_SESSION_LIMIT = 5
CERTIFICATE_RESULTS = {
    "certificate_current", "certificate_expired", "certificate_revoked", "certificate_unknown",
}
CONFIRMED_RESULTS = {"verified", *CERTIFICATE_RESULTS}
PDF_REFERENCE = re.compile(r"v1\.[0-9]{10}\.[01]\.[a-f0-9]{24}\.(?:[a-f0-9]{24}|-)\.[a-f0-9]{32}")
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
        publication_sudo = self._public_publication(token)
        if not publication_sudo:
            return self._not_found()
        if not isinstance(page, str) or not re.fullmatch(r"[1-9][0-9]{0,3}", page):
            return self._not_found()
        page = int(page)
        form = request.httprequest.form
        posted = request.httprequest.method == "POST"
        bulk = posted and form.get("verify_all") == "1"
        if bulk and ("event" in form or "origin" in form):
            return self._not_found()
        pdf_ref = form.get("pdf_ref") if posted else request.httprequest.args.get("pdf_ref")
        if pdf_ref is not None and (posted and not bulk or not self._valid_pdf_reference(token, pdf_ref)):
            return self._not_found()
        offset = (page - 1) * PAGE_SIZE
        jobs_sudo = request.env["connector.fabric.queue"].sudo().search(
            publication_sudo._confirmed_jobs_domain(),
            order="id desc", **({} if bulk else {"limit": PAGE_SIZE + 1, "offset": offset}),
        )
        origin_labels = {
            (2, "receipt_recorded"): _("Recepción"),
            (4, "receipt_temperature_recorded"): _("Control de temperatura en recepción"),
            (4, "receipt_inspection_recorded"): _("Inspección de recepción"),
        }
        labels = {
            **origin_labels,
            (1, "quality_certificate_recorded"): _("Certificado de calidad"),
            (2, "dispatch_recorded"): _("Despacho"),
            (3, "transformation_recorded"): _("Transformación"),
            (4, "dispatch_temperature_recorded"): _("Control de temperatura en despacho"),
            (5, "quality_certificate_recorded"): _("Certificado de calidad"),
        }
        page_jobs_sudo = jobs_sudo[offset:offset + PAGE_SIZE + 1] if bulk else jobs_sudo
        scope_sudo = jobs_sudo if bulk else page_jobs_sudo[:PAGE_SIZE]
        scope_sudo = scope_sudo.filtered(lambda job: (
            (job.payload.get("schemaVersion"), job.payload.get("eventType")) in labels
        ))
        visible_sudo = page_jobs_sudo[:PAGE_SIZE] & scope_sudo
        origins_by_event, origin_targets_sudo = self._origin_evidence(
            publication_sudo, scope_sudo, origin_labels,
        )
        verification = {}
        summary = None
        pdf_url = None
        certificate_comparison = None
        if bulk:
            summary = self._verify_all(scope_sudo, origins_by_event, origin_targets_sudo, labels, token)
            if pdf_ref is not None:
                certificate_comparison = self._compare_certificates(pdf_ref, summary["pdf_ref"])
            if summary["rows"]:
                summary_id = secrets.token_hex(16)
                snapshots = request.session.get(PDF_SESSION_KEY, [])
                request.session[PDF_SESSION_KEY] = [
                    *snapshots[-(PDF_SESSION_LIMIT - 1):],
                    {"id": summary_id, "qr": token, "summary": summary},
                ]
                pdf_url = f"/nexblo/lote/{token}/resumen/{summary_id}.pdf"
        elif posted:
            event_to_verify = form.get("event")
            job_sudo = visible_sudo.filtered(lambda item: item.event_uuid == event_to_verify)
            if not job_sudo:
                return self._not_found()
            if "origin" in form:
                handle = form["origin"]
                origin_sudo = origin_targets_sudo.get((event_to_verify, handle))
                if not origin_sudo:
                    return self._not_found()
                result = self._verify_in_fabric(job_sudo)
                verification[handle] = self._verify_in_fabric(origin_sudo) if result == "verified" else result
            else:
                verification[event_to_verify] = self._verify_in_fabric(job_sudo)

        rows = [{
            "event": item.event_uuid,
            "kind": labels[item.payload["schemaVersion"], item.payload["eventType"]],
            "origins": origins_by_event[item.event_uuid],
            "private_quality": item.payload["schemaVersion"] == 4,
            "certificate": item.payload["eventType"] == "quality_certificate_recorded",
            "day": item.payload["recordedAt"][:10],
            "block": item.block_number,
            "verification": verification.get(item.event_uuid),
        } for item in visible_sudo]
        auto_verify = pdf_ref is not None and not posted
        headers = dict(PUBLIC_HEADERS)
        if auto_verify:
            headers["Content-Security-Policy"] += "; script-src 'self'"
        return request.render("stock_lot_evidence_fabric.public_lot_history", {
            "rows": rows, "page": page, "has_next": len(page_jobs_sudo) > PAGE_SIZE and page < 9999,
            "lot_url": f"/nexblo/lote/{token}", "verification": verification, "summary": summary,
            "has_events": bool(rows) or page > 1, "pdf_url": pdf_url,
            "pdf_ref": pdf_ref, "auto_verify": auto_verify, "certificate_comparison": certificate_comparison,
        }, headers=headers)

    @http.route(
        "/nexblo/lote/<string:token>/resumen/<string:summary_id>.pdf",
        type="http", auth="public", methods=["GET"], sitemap=False,
    )
    def download_verification_pdf(self, token, summary_id):
        if not re.fullmatch(r"[a-f0-9]{32}", summary_id):
            return self._not_found()
        publication_sudo = self._public_publication(token)
        if not publication_sudo:
            return self._not_found()
        snapshot = next((
            item["summary"] for item in request.session.get(PDF_SESSION_KEY, [])
            if item["qr"] == token and item["id"] == summary_id
        ), None)
        if snapshot is None:
            return self._not_found()
        lot_sudo = publication_sudo.lot_id.with_context(allowed_company_ids=publication_sudo.company_id.ids)
        history_url = lot_sudo.fabric_public_url
        try:
            target = urlsplit(history_url or "")
            valid_url = (
                target.scheme in ("http", "https") and target.hostname
                and target.username is None and not target.query and not target.fragment
            )
        except ValueError:
            valid_url = False
        if not valid_url:
            return request.make_response(
                _("Configura la URL pública de Odoo para generar el código QR."),
                headers=list(PUBLIC_HEADERS.items()), status=503,
            )
        if snapshot.get("pdf_ref"):
            history_url = f"{history_url}?pdf_ref={snapshot['pdf_ref']}"
        return request.make_response(render_verification_pdf(snapshot, history_url), headers=[
            *PUBLIC_HEADERS.items(),
            ("Content-Type", "application/pdf"),
            ("Content-Disposition", content_disposition("nexblo-resumen-verificacion.pdf")),
        ])

    @staticmethod
    def _public_publication(token):
        if not re.fullmatch(r"[a-f0-9]{64}", token):
            return False
        # The QR is the access grant for this one publication.
        publication_sudo = request.env["stock.lot.fabric.publication"].sudo().search([("token", "=", token)], limit=1)
        return publication_sudo and publication_sudo.lot_id.company_id == publication_sudo.company_id and publication_sudo

    @staticmethod
    def _pdf_signature(token, body):
        return tools.hmac(request.env(su=True), "nexblo-pdf-reference", (token, body))[:32]

    def _make_pdf_reference(self, token, checked_at, certificates):
        # Only keyed fingerprints of the certificate set and its verified states leave the server.
        env_sudo = request.env(su=True)
        members = tools.hmac(env_sudo, "nexblo-pdf-certificate-set", (token, sorted(certificates)))[:24]
        status = "-"
        if all(value in CERTIFICATE_RESULTS for value in certificates.values()):
            status = tools.hmac(env_sudo, "nexblo-pdf-certificate-states", (token, sorted(certificates.items())))[:24]
        body = f"v1.{int(checked_at.timestamp())}.{int(bool(certificates))}.{members}.{status}"
        return f"{body}.{self._pdf_signature(token, body)}"

    def _valid_pdf_reference(self, token, reference):
        if not PDF_REFERENCE.fullmatch(reference):
            return False
        body, signature = reference.rsplit(".", 1)
        return hmac.compare_digest(signature, self._pdf_signature(token, body))

    @staticmethod
    def _compare_certificates(previous, current):
        timestamp, had_certificates, old_set, old_states = previous.split(".")[1:-1]
        has_certificates, new_set, new_states = current.split(".")[2:-1]
        if had_certificates == has_certificates == "0":
            text = _("El PDF y la consulta actual no contienen certificados publicados.")
        elif old_set != new_set:
            text = _("Cambió el conjunto de certificados publicados desde que se generó el PDF.")
        elif "-" in (old_states, new_states):
            text = _("No se pudo confirmar si cambió el estado del certificado de este PDF.")
        elif old_states != new_states:
            text = _("Cambió el estado de al menos un certificado desde que se generó el PDF.")
        else:
            text = _("El estado del certificado coincide con el del PDF.")
        return {
            "text": text,
            "date": datetime.fromtimestamp(int(timestamp), timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
        }

    def _origin_evidence(self, publication_sudo, scope_sudo, origin_labels):
        inputs_by_event = {
            job.event_uuid: self._origin_ids(job.payload) for job in scope_sudo
            if job.payload["eventType"] == "transformation_recorded"
        }
        origin_jobs_sudo = {}
        if any(inputs_by_event.values()):
            for job in publication_sudo.lot_id._public_fabric_origin_jobs():
                payload = job.payload
                if (payload.get("schemaVersion"), payload.get("eventType")) in origin_labels:
                    origin_jobs_sudo.setdefault((job.channel, payload.get("lotId")), []).append(job)

        token_key = bytes.fromhex(publication_sudo.token)
        origins_by_event = {}
        origin_targets_sudo = {}
        for parent in scope_sudo:
            origins = []
            for lot_id in inputs_by_event.get(parent.event_uuid, ()):
                alias = hmac.digest(token_key, bytes.fromhex(lot_id), "sha256").hex()[:20]
                evidence = []
                for origin in origin_jobs_sudo.get((parent.channel, lot_id), ()):
                    payload = origin.payload
                    handle = hmac.digest(
                        token_key, f"{parent.event_uuid}:{origin.event_uuid}".encode(), "sha256",
                    ).hex()
                    origin_targets_sudo[parent.event_uuid, handle] = origin
                    evidence.append({
                        "handle": handle,
                        "kind": origin_labels[payload["schemaVersion"], payload["eventType"]],
                        "day": payload["recordedAt"][:10],
                        "private_quality": payload["schemaVersion"] == 4,
                    })
                origins.append({"alias": alias, "evidence": evidence})
            origins_by_event[parent.event_uuid] = origins
        return origins_by_event, origin_targets_sudo

    def _verify_all(self, scope_sudo, origins, origin_targets_sudo, labels, token):
        deadline = monotonic() + BULK_VERIFY_SECONDS
        results = {}

        def verify(job_sudo):
            if job_sudo.id not in results:
                remaining = deadline - monotonic()
                if remaining < 0.1:
                    return "pending"
                connect_timeout = min(3, remaining / 4)
                results[job_sudo.id] = self._verify_in_fabric(
                    job_sudo, timeout=(connect_timeout, min(12, remaining - connect_timeout)),
                )
            return results[job_sudo.id]

        rows = []
        certificates = {}
        origin_rows = {}
        missing_origins = {}
        origins_with_evidence = set()
        for job in scope_sudo:
            payload = job.payload
            status = verify(job)
            if payload["eventType"] == "quality_certificate_recorded":
                certificates[job.event_uuid] = status
            rows.append({
                "kind": labels[payload["schemaVersion"], payload["eventType"]],
                "day": payload["recordedAt"][:10], "alias": None, "status": status,
            })
            for origin in origins[job.event_uuid]:
                alias = origin["alias"]
                if not origin["evidence"]:
                    missing_origins[alias] = {
                        "kind": _("Recepción y controles de calidad"), "day": None,
                        "alias": alias, "status": "no_evidence",
                    }
                    continue
                origins_with_evidence.add(alias)
                for evidence in origin["evidence"]:
                    target_sudo = origin_targets_sudo[job.event_uuid, evidence["handle"]]
                    row = origin_rows.setdefault(target_sudo.id, {
                        "kind": evidence["kind"], "day": evidence["day"], "alias": alias,
                        "status": "unverified_link",
                    })
                    if status == "verified":
                        row["status"] = verify(target_sudo)
        rows.extend(origin_rows.values())
        total = len(rows)
        rows.extend(row for alias, row in missing_origins.items() if alias not in origins_with_evidence)
        status_labels = {
            "verified": _("Confirmado en Fabric"),
            "certificate_current": _("Confirmado en Fabric · Certificado vigente"),
            "certificate_revoked": _("Confirmado en Fabric · Certificado revocado"),
            "certificate_expired": _("Confirmado en Fabric · Certificado vencido"),
            "certificate_unknown": _("Confirmado en Fabric · Sin fecha de vigencia registrada"),
            "mismatch": _("La evidencia difiere del registro en Fabric"),
            "unavailable": _("Fabric no disponible para esta comprobación"),
            "unverified_link": _("Vínculo con la transformación sin confirmar"),
            "pending": _("Comprobación pendiente por tiempo de espera"),
            "no_evidence": _("Sin evidencia de origen disponible"),
        }
        for row in rows:
            row["status_label"] = status_labels[row["status"]]
        checked_at = datetime.now(timezone.utc)
        return {
            "rows": rows, "total": total,
            "confirmed": sum(row["status"] in CONFIRMED_RESULTS for row in rows),
            "checked_at": checked_at.strftime("%Y-%m-%d %H:%M:%S UTC"),
            "pdf_ref": self._make_pdf_reference(token, checked_at, certificates),
        }

    @staticmethod
    def _origin_ids(payload):
        inputs = payload.get("inputLotIds")
        if not isinstance(inputs, list) or not all(
            isinstance(lot_id, str) and re.fullmatch(r"[a-f0-9]{64}", lot_id) for lot_id in inputs
        ):
            return []
        return list(dict.fromkeys(inputs))

    @staticmethod
    def _verify_in_fabric(job_sudo, **gateway_options):
        payload = job_sudo.payload
        certificate = payload["eventType"] == "quality_certificate_recorded"
        try:
            receipt = job_sudo._gateway_call("verify", {
                "eventId": job_sudo.event_uuid, "transactionId": job_sudo.tx_id,
                **({"certificateStatus": True} if certificate else {}),
            }, **gateway_options)
        except GatewayUnavailable:
            return "unavailable"
        stored = receipt.get("event")
        if (
            receipt.get("transactionId") == job_sudo.tx_id
            and receipt.get("successful") is True
            and type(receipt.get("code")) is int and receipt["code"] == 0
            and receipt.get("blockNumber") == job_sudo.block_number
            and isinstance(stored, dict)
            and {key: stored.get(key) for key in payload} == payload
            and job_sudo._verify_public_fabric_evidence()
        ):
            if certificate:
                status = receipt.get("certificateStatus")
                if (
                    not isinstance(status, dict) or type(status.get("revoked")) is not bool
                    or "validUntil" not in status or status["validUntil"] != payload.get("validUntil")
                ):
                    return "mismatch"
                if status["revoked"]:
                    return "certificate_revoked"
                if not status["validUntil"]:
                    return "certificate_unknown"
                today = datetime.now(timezone.utc).date().isoformat()
                return "certificate_current" if status["validUntil"] >= today else "certificate_expired"
            return "verified"
        return "mismatch"

    @staticmethod
    def _not_found():
        return request.make_response(_("Enlace no disponible."), headers=list(PUBLIC_HEADERS.items()), status=404)
