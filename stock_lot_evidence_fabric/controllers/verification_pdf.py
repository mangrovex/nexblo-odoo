from io import BytesIO
from xml.sax.saxutils import escape, quoteattr

from reportlab.graphics.barcode import createBarcodeDrawing
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.platypus import LongTable, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from odoo import _


def render_verification_pdf(summary, history_url):
    output = BytesIO()
    navy = colors.HexColor("#142A50")
    muted = colors.HexColor("#41536C")
    blue = colors.HexColor("#1C4AA0")
    title = _("Resumen de verificación")
    document = SimpleDocTemplate(
        output, pagesize=A4, leftMargin=42, rightMargin=42, topMargin=42, bottomMargin=48,
        title=f"Nexblo | {title}", author="Nexblo",
    )
    body = ParagraphStyle("Body", fontName="Helvetica", fontSize=10, leading=14, textColor=navy)
    small = ParagraphStyle("Small", parent=body, fontSize=9, leading=12, textColor=muted)
    heading = ParagraphStyle("Title", parent=body, fontName="Helvetica-Bold", fontSize=24, leading=28)
    brand = ParagraphStyle("Brand", parent=body, fontName="Helvetica-Bold", textColor=blue)
    count = ParagraphStyle("Count", parent=body, fontName="Helvetica-Bold", fontSize=13, leading=17)
    column = ParagraphStyle("Column", parent=small, fontName="Helvetica-Bold", textColor=colors.white)

    def para(value, style=body):
        return Paragraph(escape(str(value)), style)

    qr = createBarcodeDrawing("QR", value=history_url, width=120, height=120, barLevel="M", barBorder=4)
    link_text = escape(_("Abrir historial del lote"))
    link = Paragraph(f"<link href={quoteattr(history_url)}>{link_text}</link>", brand)
    instructions = para(
        _("Escanea el QR o abre el historial para verificar en Fabric y saber si el certificado cambió de estado.")
        if summary.get("pdf_ref") else
        _("Escanea el QR o abre el historial para volver a verificar en Fabric la trazabilidad y el estado actual del certificado."),
        body,
    )
    access = Table([[[link, Spacer(1, 4), instructions], qr]], colWidths=[document.width - 148, 136], hAlign="LEFT")
    access.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (0, 0), colors.HexColor("#EEF3FA")),
        ("BOX", (0, 0), (-1, -1), 0.5, colors.HexColor("#C7D4E7")),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 12),
        ("ALIGN", (1, 0), (1, 0), "CENTER"),
    ]))

    rows = [[para(label, column) for label in (
        _("Evento"), _("Lote"), _("Fecha UTC"), _("Resultado"),
    )]]
    for row in summary["rows"]:
        lot = para(_("Lote consultado"), small)
        if row["alias"]:
            lot = Paragraph(f"{escape(_('Origen'))}<br/>{escape(row['alias'])}", small)
        rows.append([
            para(row["kind"]), lot, para(row["day"] or "-", small), para(row["status_label"]),
        ])
    table = LongTable(
        rows, colWidths=[145, 116, 67, document.width - 340], repeatRows=1, hAlign="LEFT",
    )
    table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), navy),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), (colors.white, colors.HexColor("#EEF3FA"))),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("TOPPADDING", (0, 0), (-1, -1), 8),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
        ("LINEBELOW", (0, -1), (-1, -1), 0.5, colors.HexColor("#C7D4E7")),
    ]))

    def page_footer(canvas, doc):
        canvas.saveState()
        canvas.setStrokeColor(colors.HexColor("#C7D4E7"))
        canvas.line(doc.leftMargin, 34, A4[0] - doc.rightMargin, 34)
        canvas.setFont("Helvetica", 8)
        canvas.setFillColor(muted)
        canvas.drawString(doc.leftMargin, 22, "Nexblo · Hyperledger Fabric")
        canvas.drawRightString(A4[0] - doc.rightMargin, 22, str(doc.page))
        canvas.restoreState()

    document.build([
        para("Nexblo", brand),
        Spacer(1, 7),
        para(title, heading),
        Spacer(1, 6),
        para(_("Consulta realizada el %s", summary["checked_at"]), small),
        Spacer(1, 12),
        access,
        Spacer(1, 16),
        para(_(
            "%(confirmed)s de %(total)s eventos confirmados en Fabric",
            confirmed=summary["confirmed"], total=summary["total"],
        ), count),
        Spacer(1, 12),
        table,
        Spacer(1, 12),
        para(_("El estado del certificado corresponde a la fecha y hora de esta verificación."), small),
    ], onFirstPage=page_footer, onLaterPages=page_footer)
    return output.getvalue()
