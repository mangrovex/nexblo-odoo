import { _t } from "@web/core/l10n/translation";
import { rpc } from "@web/core/network/rpc";
import { registry } from "@web/core/registry";
import { user } from "@web/core/user";
import { downloadReport } from "@web/webclient/actions/reports/utils";

export async function recordLabelPrint(env, action, print) {
    const outcome = await print();
    if (outcome === "awaiting_iot") {
        env.services.notification.add(_t("Aún no hay respuesta del controlador de impresión."), { type: "warning" });
        return true;
    }
    await env.services.orm.call("stock.nexblo.label.print.log", "action_record_print_outcome", [
        action.context.nexblo_print_log_ids, outcome,
    ]);
    if (!["pdf", "sent"].includes(outcome)) {
        env.services.notification.add(_t("Consulta el motivo y reintenta desde Impresiones Nexblo."), {
            title: _t("Falló la impresión Nexblo"),
            type: "danger",
        });
    }
    return true;
}

registry.category("ir.actions.report handlers").add("nexblo_label_pdf", (action, options, env) => {
    if (!action.context?.nexblo_print_log_ids?.length) {
        return false;
    }
    return recordLabelPrint(env, action, async () => {
        env.services.ui.block();
        try {
            const result = await downloadReport(rpc, action, "pdf", { ...user.context, ...action.context });
            return result.success ? "pdf" : "pdf_error";
        } catch {
            return "pdf_error";
        } finally {
            env.services.ui.unblock();
        }
    });
}, { sequence: 40 });
