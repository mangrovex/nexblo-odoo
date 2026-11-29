import { Component, onMounted, onWillUnmount, reactive, useState } from "@odoo/owl";
import { browser } from "@web/core/browser/browser";
import { Dialog } from "@web/core/dialog/dialog";
import { _t } from "@web/core/l10n/translation";
import { registry } from "@web/core/registry";
import { useService } from "@web/core/utils/hooks";

const OUTCOMES = {
    pending: [_t("Pendiente"), _t("En espera del resultado del trabajo.")],
    sent: [_t("Aceptada por IoT"), _t("IoT recibió el trabajo. Falta la confirmación de impresión.")],
    printed: [_t("Impresión completada"), _t("CUPS confirmó que el trabajo terminó.")],
    pdf: [_t("PDF entregado"), _t("Odoo entregó el PDF para imprimir.")],
    failed: [_t("Volvió a fallar"), _t("El intento falló.")],
    unavailable: [_t("No disponible"), _t("Ya no se puede consultar este intento.")],
};

export class NexbloRetrySummary extends Component {
    static template = "stock_lot_evidence_fabric.NexbloRetrySummary";
    static components = { Dialog };
    static props = { batchId: Number, attempts: Array, skipped: Array, dispatchIssues: Object, dispatch: Function, close: Function };

    setup() {
        this.orm = useService("orm");
        this.dispatchIssues = useState(this.props.dispatchIssues);
        this.state = useState({
            attempts: this.props.attempts.map((entry) => ({ ...entry, state: "pending", reason: "" })),
            skipped: [...this.props.skipped],
            connectionError: false,
            retrying: false,
            retryError: false,
        });
        onMounted(() => this.refresh());
        onWillUnmount(() => {
            this.closed = true;
            browser.clearTimeout(this.timer);
        });
    }

    outcome(attempt) {
        return OUTCOMES[attempt.state] || OUTCOMES.pending;
    }

    reason(attempt) {
        if (attempt.state === "pending" && this.dispatchIssues[attempt.id]) {
            return _t("Odoo no pudo verificar el envío de este trabajo.");
        }
        return attempt.reason || this.outcome(attempt)[1];
    }

    get counts() {
        const rows = this.state.attempts;
        return {
            printed: rows.filter((row) => row.state === "printed").length,
            failed: this.failedAttempts.length,
            waiting: rows.filter((row) => ["pending", "sent"].includes(row.state)).length,
            skipped: this.state.skipped.length,
        };
    }

    get failedAttempts() {
        return this.state.attempts.filter((row) => row.state === "failed" && !row.retryId);
    }

    async retryFailed() {
        const failed = this.failedAttempts;
        if (!failed.length || this.state.retrying) {
            return;
        }
        this.state.retrying = true;
        this.state.retryError = false;
        try {
            // A prepared retry must still be dispatched if the summary closes during the RPC.
            const { params } = await this.env.services.orm.call(
                "stock.nexblo.retry.batch", "action_retry_attempts",
                [[this.props.batchId], failed.map((row) => row.id)]
            );
            if (this.closed) {
                await this.props.dispatch(params.reports);
                return;
            }
            const byOriginal = new Map(params.attempts.map((entry) => [entry.original, entry.id]));
            for (const row of failed) {
                row.retryId = byOriginal.get(row.id);
            }
            this.state.attempts.push(...params.attempts.map((entry) => ({ ...entry, state: "pending", reason: "" })));
            for (const reason of params.skipped) {
                if (!this.state.skipped.includes(reason)) {
                    this.state.skipped.push(reason);
                }
            }
            void this.refresh();
            await this.props.dispatch(params.reports);
        } catch {
            this.state.retryError = true;
        } finally {
            this.state.retrying = false;
        }
    }

    async refresh() {
        const waiting = this.state.attempts.filter((row) => ["pending", "sent"].includes(row.state));
        if (!waiting.length || this.closed || this.refreshing) {
            return;
        }
        browser.clearTimeout(this.timer);
        this.refreshing = true;
        try {
            const records = await this.orm.searchRead(
                "stock.nexblo.label.print.log", [["id", "in", waiting.map((row) => row.id)]],
                ["state", "failure_reason", "retry_id"]
            );
            if (this.closed) {
                return;
            }
            const byId = new Map(records.map((record) => [record.id, record]));
            for (const row of waiting) {
                const record = byId.get(row.id);
                row.state = record?.state || "unavailable";
                row.reason = record?.failure_reason || "";
                row.retryId = record?.retry_id?.[0];
            }
            this.state.connectionError = false;
        } catch {
            this.state.connectionError = true;
        } finally {
            this.refreshing = false;
        }
        if (!this.closed && this.state.attempts.some((row) => ["pending", "sent"].includes(row.state))) {
            this.timer = browser.setTimeout(() => this.refresh(), 2000);
        }
    }
}

registry.category("actions").add("nexblo_retry_summary", async (env, action, options) => {
    const { batchId, reports, attempts, skipped } = action.params;
    let closed = false;
    let dispatching = 0;
    const dispatchIssues = reactive({});
    const reload = () => options.onClose ? options.onClose() : env.services.action.doAction("soft_reload");
    let queue = Promise.resolve();
    const send = async (jobs) => {
        try {
            for (const report of jobs) {
                try {
                    await env.services.action.doAction(report);
                } catch {
                    for (const id of report.context.nexblo_print_log_ids) {
                        dispatchIssues[id] = true;
                    }
                }
            }
        } finally {
            if (!--dispatching && closed) {
                await reload();
            }
        }
    };
    const dispatch = (jobs) => {
        dispatching++;
        queue = queue.then(() => send(jobs));
        return queue;
    };
    env.services.dialog.add(NexbloRetrySummary, { batchId, attempts, skipped, dispatchIssues, dispatch }, {
        onClose: () => {
            closed = true;
            if (!dispatching) {
                return reload();
            }
        },
    });
    await dispatch(reports);
});
