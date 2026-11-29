import json
import os
import re
from datetime import timedelta
from urllib.parse import urlsplit

import requests

from odoo import api, fields, models


class GatewayUnavailable(Exception):
    """The outcome could not be established from this Gateway response."""


def company_gateway(company_id):
    try:
        entry = json.loads(os.environ.get("NEXBLO_FABRIC_COMPANIES", "{}")).get(str(company_id))
        if not isinstance(entry, dict):
            return None
        url = urlsplit(entry["url"])
        valid_transport = url.scheme == "https" or (
            url.scheme == "http" and url.hostname in {"127.0.0.1", "::1", "localhost"}
        )
        if (
            valid_transport and url.hostname and not url.username and not url.password
            and not url.query and not url.fragment and entry.get("token") and entry.get("channel")
            and all(isinstance(entry.get(key), str) for key in ("url", "token", "channel"))
        ):
            return entry
    except (AttributeError, KeyError, TypeError, ValueError):
        pass
    return None


class FabricQueue(models.Model):
    _name = "connector.fabric.queue"
    _description = "Cola de eventos de Fabric"
    _rec_name = "event_uuid"
    _order = "next_attempt_at, id"
    _check_company_auto = True

    company_id = fields.Many2one("res.company", required=True, index=True, ondelete="restrict")
    event_uuid = fields.Char(required=True, readonly=True)
    channel = fields.Char(required=True, readonly=True)
    payload = fields.Json(required=True, readonly=True)
    state = fields.Selection([
        ("queued", "En cola"),
        ("prepared", "Preparado para envío"),
        ("valid", "Confirmado válido"),
        ("invalid", "Registrado inválido"),
        ("failed", "Sin confirmación"),
    ], default="queued", required=True, readonly=True, index=True)
    attempt_count = fields.Integer(readonly=True)
    next_attempt_at = fields.Datetime(default=fields.Datetime.now, required=True, readonly=True, index=True)
    tx_id = fields.Char(string="Transacción Fabric", readonly=True)
    envelope = fields.Text(readonly=True, groups="base.group_system")
    seal = fields.Char(readonly=True, groups="base.group_system")
    block_number = fields.Char(string="Bloque", readonly=True)
    validation_code = fields.Integer(string="Código de validación", readonly=True)
    confirmed_at = fields.Datetime(readonly=True)
    last_error = fields.Char(readonly=True)

    _unique_event = models.Constraint("UNIQUE(event_uuid)", "El evento ya existe en la cola de Fabric.")

    @api.model
    def _cron_send_fabric_events(self, limit=12):
        assert self.env.context.get("cron_id"), "Fabric queue requires a cron transaction"
        cron = self.env["ir.cron"]
        domain = [("state", "in", ["queued", "prepared"]), ("next_attempt_at", "<=", fields.Datetime.now())]
        jobs = self.search(domain, limit=limit)
        if not cron._commit_progress(remaining=len(jobs)):
            return
        for job in jobs:
            job = job.try_lock_for_update().filtered_domain(domain)
            if job:
                job._process_stage()
            if not cron._commit_progress(1):
                break

    def _gateway_call(self, endpoint, body, *, timeout=(3, 24)):
        config = company_gateway(self.company_id.id)
        if not config or config["channel"] != self.channel:
            raise GatewayUnavailable("Configuración del Gateway ausente o canal diferente.")
        try:
            response = requests.post(
                config["url"].rstrip("/") + "/" + endpoint,
                headers={"Authorization": "Bearer " + config["token"]},
                json=body,
                timeout=timeout,
                allow_redirects=False,
            )
            if response.status_code != 200:
                raise GatewayUnavailable(f"Gateway HTTP {response.status_code}.")
            result = response.json()
        except requests.exceptions.RequestException as error:
            raise GatewayUnavailable("La comunicación con Gateway no se pudo confirmar.") from error
        if not isinstance(result, dict) or result.get("channel") != self.channel:
            raise GatewayUnavailable("Respuesta de Gateway sin canal verificable.")
        return result

    def _process_stage(self):
        self.ensure_one()
        try:
            if self.state == "queued":
                result = self._gateway_call("prepare", {"event": self.payload})
                tx_id = result.get("transactionId")
                envelope = result.get("envelope")
                seal = result.get("seal")
                if (
                    not isinstance(tx_id, str) or not re.fullmatch(r"[0-9a-f]{64}", tx_id)
                    or not isinstance(envelope, str) or not 0 < len(envelope) <= 2_000_000
                    or not isinstance(seal, str) or not re.fullmatch(r"[0-9a-f]{64}", seal)
                ):
                    raise GatewayUnavailable("El Gateway no devolvió una transacción preparada utilizable.")
                # The cron commits these bytes before a later iteration can submit them.
                self.write({
                    "state": "prepared", "tx_id": tx_id, "envelope": envelope, "seal": seal,
                    "attempt_count": 0, "last_error": False,
                })
                return

            result = self._gateway_call("deliver", {
                "transactionId": self.tx_id, "envelope": self.envelope, "seal": self.seal,
            })
            code = result.get("code")
            block = result.get("blockNumber")
            if (
                result.get("transactionId") != self.tx_id
                or type(code) is not int or not 0 <= code <= 255
                or code == 254  # NOT_VALIDATED is not a final validation result.
                or result.get("successful") is not (code == 0)
                or not isinstance(block, str) or not re.fullmatch(r"(0|[1-9][0-9]{0,19})", block)
                or int(block) > 2**64 - 1
            ):
                raise GatewayUnavailable("La respuesta no contiene una confirmación final de la transacción.")
            self.write({
                "state": "valid" if code == 0 else "invalid",
                "block_number": block, "validation_code": code, "confirmed_at": fields.Datetime.now(),
                "last_error": False, "envelope": False, "seal": False,
            })
        except GatewayUnavailable as error:
            attempts = self.attempt_count + 1
            self.write({
                "attempt_count": attempts,
                "state": "failed" if attempts >= 8 else self.state,
                "next_attempt_at": fields.Datetime.now() + timedelta(seconds=min(3600, 60 * 2 ** (attempts - 1))),
                "last_error": str(error),
            })
