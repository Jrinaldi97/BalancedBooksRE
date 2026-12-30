"""Period columns for a single reviewed property measure. No saved ledger runs."""

import csv
from io import BytesIO, StringIO

from app.portfolio.service import fail
from app.portfolio.statement_exports import (
    _label_text,
    _money,
    _safe_cell,
    save_content,
)


def _rows(report):
    for row in report["rows"]:
        yield (
            "property" if row["property_id"] else "unassigned",
            row["property_id"],
            row["property_name"] or "Unassigned",
            row["entity_id"],
            row["period_values"],
            row[report["metric"]],
        )
    yield (
        "total",
        None,
        "Total",
        None,
        report["period_totals"],
        report["totals"][report["metric"]],
    )


def csv_bytes(report):
    out = StringIO(newline="")
    writer = csv.writer(out)
    writer.writerow(
        [
            "row_kind",
            "property_id",
            "property_name",
            "entity_id",
            "basis",
            "view",
            "metric",
            "period",
            "aggregation",
            "readiness",
            "scope_entity_id",
            "scope_property_id",
            "unassigned_only",
            "book_digest",
            *[p["start"] + "/" + p["end"] for p in report["periods"]],
            "whole_range_cents",
        ]
    )
    for kind, pid, name, eid, values, total in _rows(report):
        writer.writerow(
            [
                kind,
                pid,
                _safe_cell(name),
                eid,
                report["basis"],
                report["view"],
                report["metric"],
                report["period"],
                report["aggregation"],
                report["readiness"],
                report["filters"]["entity_id"],
                report["filters"]["property_id"],
                report["filters"]["unassigned_only"],
                report["book_digest"],
                *values,
                total,
            ]
        )
    return out.getvalue().encode("utf-8")


def pdf_bytes(report):
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import landscape, letter
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.platypus import (
        SimpleDocTemplate,
        LongTable,
        TableStyle,
        Paragraph,
        PageBreak,
    )

    out = BytesIO()
    dark, teal, pale = map(colors.HexColor, ("#153944", "#07665D", "#EAF3F2"))
    doc = SimpleDocTemplate(
        out,
        pagesize=landscape(letter),
        topMargin=90,
        bottomMargin=60,
        leftMargin=30,
        rightMargin=30,
        title="Property activity",
        author="BalancedBooksRE",
    )
    metric = report["metric"].removesuffix("_cents").replace("_", " ").capitalize()
    basis = (
        "Accrual" if report["basis"] == "accrual" else "Modified cash (bank posting)"
    )
    scope = report["filters"]
    prop = (
        "Unassigned only"
        if scope["unassigned_only"]
        else (
            f"Property {scope['property_id']}"
            if scope["property_id"]
            else "All properties and unassigned"
        )
    )
    holder = f"Entity {scope['entity_id']}" if scope["entity_id"] else "All entities"
    convention = {
        "sum": "Sum of columns",
        "first_opening": "First opening",
        "last_ending": "Last ending",
    }[report["aggregation"]]
    legend = f"{basis}    /    {holder}    /    {prop}    /    {report['period'].capitalize()}    /    USD"
    foot = f"Full range = {convention.lower()} across all panels. Allocations as of {report['end']}. Verify coverage separately."
    style = ParagraphStyle(
        "property", fontName="Helvetica", fontSize=9, leading=11, textColor=dark
    )
    headings = ParagraphStyle(
        "head",
        fontName="Helvetica-Bold",
        fontSize=8,
        leading=10,
        textColor=colors.white,
        alignment=2,
    )

    def page(c, doc):
        c.saveState()
        c.setFillColor(teal)
        c.setFont("Helvetica-Bold", 9)
        c.drawString(36, 578, "BALANCEDBOOKSRE    /    PROPERTY ACTIVITY")
        c.drawRightString(
            756,
            578,
            "PROVISIONAL     |     " + report["start"] + "   to   " + report["end"],
        )
        c.setFillColor(dark)
        c.setFont("Helvetica-Bold", 19)
        c.drawString(36, 550, metric)
        c.setFont("Helvetica", 10)
        c.drawString(36, 532, legend)
        c.setFont("Helvetica", 8)
        c.drawString(36, 40, foot)
        c.drawString(36, 26, "Book revision   " + report["book_digest"])
        c.drawRightString(756, 26, f"Page {doc.page}")
        c.restoreState()

    story = []
    # Keep every signed amount on one line. Wider figures use fewer columns.
    from reportlab.pdfbase.pdfmetrics import stringWidth

    rows = list(_rows(report))
    size = max(
        86,
        14
        + max(
            stringWidth(_money(n), "Helvetica-Bold", 9)
            for *_, vs, total in rows
            for n in [*vs, total]
        ),
    )
    width = min(5, int(540 // size) - 1)
    if width < 1 or len(rows) * ((len(report["periods"]) + width - 1) // width) > 3500:
        fail("export_bounds", "Use CSV for this many figures or narrow the PDF scope")
    for first in range(0, len(report["periods"]), width):
        if story:
            story.append(PageBreak())
        periods = report["periods"][first : first + width]
        title = (
            "Property / entity ID"
            if report["view"] == "property_entity"
            else "Property"
        )
        data = [
            [
                title,
                *[
                    Paragraph(
                        p["start"]
                        + ("<br/>to " + p["end"] if p["start"] != p["end"] else ""),
                        headings,
                    )
                    for p in periods
                ],
                "Full range",
            ]
        ]
        for kind, pid, name, eid, values, total in rows:
            label = (
                (f"{pid}  /  " if pid else "") + name + (f"  /  E{eid}" if eid else "")
            )
            data.append(
                [
                    Paragraph(_label_text(label)[0], style),
                    *[_money(n) for n in values[first : first + width]],
                    _money(total),
                ]
            )
        count = len(periods) + 1
        table = LongTable(
            data, colWidths=[720 - size * count] + [size] * count, repeatRows=1
        )
        table.setStyle(
            TableStyle(
                [
                    ("FONTNAME", (0, 0), (-1, -1), "Helvetica"),
                    ("FONTSIZE", (0, 0), (-1, -1), 9),
                    ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                    ("ALIGN", (1, 0), (-1, -1), "RIGHT"),
                    (
                        "ROWBACKGROUNDS",
                        (0, 1),
                        (-1, -1),
                        [colors.white, colors.HexColor("#F4F7F8")],
                    ),
                    ("BACKGROUND", (0, 0), (-1, 0), dark),
                    ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                    ("TEXTCOLOR", (1, 1), (-1, -1), dark),
                    ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                    ("FONTNAME", (-1, 1), (-1, -1), "Helvetica-Bold"),
                    ("FONTNAME", (1, -1), (-1, -1), "Helvetica-Bold"),
                    ("BACKGROUND", (0, -1), (-1, -1), pale),
                    ("LINEABOVE", (0, -1), (-1, -1), 1, teal),
                    ("TOPPADDING", (0, 0), (-1, -1), 6),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
                ]
            )
        )
        story.append(table)
    doc.build(story, onFirstPage=page, onLaterPages=page)
    return out.getvalue()


def save(folder, report, file_format):
    if file_format not in ("csv", "pdf"):
        fail("export_format", "Choose PDF or CSV")
    content = csv_bytes(report) if file_format == "csv" else pdf_bytes(report)
    receipt = save_content(
        folder, report, file_format, content, "Properties", report["end"]
    )
    return dict(
        **receipt,
        metric=report["metric"],
        period=report["period"],
        row_count=report["row_count"],
        period_count=len(report["periods"]),
        aggregation=report["aggregation"],
    )
