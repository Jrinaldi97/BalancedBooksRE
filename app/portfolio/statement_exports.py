"""Local statement files, rendered from exactly one comparative statement packet."""

import csv
from decimal import Decimal
from functools import lru_cache
from hashlib import sha256
from io import BytesIO, StringIO
import os
from pathlib import Path
import tempfile
import uuid
from xml.sax.saxutils import escape

from app.portfolio.service import fail

TITLES = {
    "balance_sheet": "Balance sheet",
    "income_statement": "Income statement",
    "changes_in_equity": "Changes in equity",
    "cash_flows": "Cash flows",
    "basis_reconciliation": "Reporting bases",
    "checks": "Statement differences",
}
LABELS = {
    "assets_cents": "Total assets",
    "liabilities_cents": "Total liabilities",
    "equity_cents": "Total equity",
    "accumulated_income_cents": "Accumulated income within equity",
    "accrual_net_income_cents": "Accrual net income",
    "modified_cash_net_income_cents": "Modified cash net income",
    "bank_management_net_cents": "Bank management net activity",
    "trial_balance_difference_cents": "Trial balance",
    "equity_rollforward_difference_cents": "Equity roll-forward",
    "cash_flow_difference_cents": "Cash flows",
    "balance_sheet_difference_cents": "Balance sheet",
}


def _label(key):
    return LABELS.get(key, key.removesuffix("_cents").replace("_", " ").capitalize())


def _figures(pack, group):
    for key, amount in pack["current"]["totals"][group].items():
        if pack["comparison"]:
            old = pack["comparison"]["totals"][group][key]
            yield _label(key), amount, old, amount - old
        else:
            yield _label(key), amount, None, None


def _safe_cell(value):
    if isinstance(value, str) and value.lstrip("\ufeff \r\n\t").startswith(
        ("=", "+", "-", "@")
    ):
        return "'" + value
    return value


def csv_bytes(pack):
    """One rectangular UTF-8 table. Keep amounts as exact signed integer cents."""
    output = StringIO(newline="")
    common = {
        "basis": pack["basis"],
        "scope": pack["scope_label"],
        "readiness": pack["readiness"],
        "property_filter": pack["property_id"],
        "reporting_group": pack["group_id"],
        "current_start": pack["current"]["start"],
        "current_end": pack["current"]["end"],
        "comparison_start": (pack["comparison"] or {}).get("start"),
        "comparison_end": (pack["comparison"] or {}).get("end"),
        "book_digest": pack["book_digest"],
    }
    cols = [
        "section",
        "row_kind",
        "period",
        "entity_id",
        "account_id",
        "label",
        "current_cents",
        "comparison_cents",
        "change_cents",
        "event_id",
        "line_id",
        "allocation_event_id",
        "group_adjustment_id",
        "adjustment_line_number",
        "adjustment_basis",
        "date",
        "property_id",
        "debit_cents",
        "credit_cents",
        "net_income_difference_cents",
        "text",
        *common,
    ]
    writer = csv.DictWriter(output, fieldnames=cols)
    writer.writeheader()

    def emit(section, kind, **row):
        values = dict(section=section, row_kind=kind, **row, **common)
        writer.writerow({k: _safe_cell(v) for k, v in values.items()})

    for item in pack["entities"]:
        emit("scope", "entity", entity_id=item["entity_id"], label=item["name"])
    if pack["property_id"]:
        emit(
            "scope",
            "property",
            property_id=pack["property_id"],
            label=pack["property_name"],
        )
    for section in TITLES:
        for row in pack["sections"].get(section, []):
            emit(
                section,
                row["type"],
                label=row["name"],
                **{
                    k: row[k]
                    for k in (
                        "entity_id",
                        "account_id",
                        "current_cents",
                        "comparison_cents",
                        "change_cents",
                    )
                },
            )
        for label, value, old, delta in _figures(pack, section):
            emit(
                section,
                "total",
                label=label,
                current_cents=value,
                comparison_cents=old,
                change_cents=delta,
            )
    for section in ("noncash", "mixed_financing"):
        for row in pack["sections"][section]:
            emit(
                section,
                row["role"],
                label=row["name"],
                **{k: v for k, v in row.items() if k not in ("name", "role")},
            )
    for item in pack["sections"]["basis_adjustments"]:
        emit(
            "basis_adjustments",
            "adjustment",
            period=item["period"],
            event_id=item["event_id"],
            group_adjustment_id=item["group_adjustment_id"],
            text=item["reason"] + (" [excerpt]" if item["reason_truncated"] else ""),
            net_income_difference_cents=item["net_income_difference_cents"],
        )
    for item in pack["sections"]["group_adjustments"]:
        emit(
            "group_adjustments",
            "cash_event_reference" if "event_id" in item else "workpaper_line",
            label=item.get("name"),
            text=item["reason"] + (" [excerpt]" if item["reason_truncated"] else ""),
            **{
                k: v
                for k, v in item.items()
                if k not in ("name", "reason", "reason_truncated")
            },
        )
    for text in pack["notes"]:
        emit("scope", "note", text=text)
    for note in pack["sections"]["limitations"]:
        emit("limitations", "note", **note)
    return output.getvalue().encode("utf-8-sig")


def _money(cents):
    value = f"{Decimal(abs(cents)) / 100:,.2f}"
    return f"({value})" if cents < 0 else value


@lru_cache(maxsize=1)
def _unicode_face():
    """Embed only the glyphs used, when the host supplies a suitable font."""
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont, TTFError

    for path in (
        Path("/System/Library/Fonts/Supplemental/Arial Unicode.ttf"),
        Path("/System/Library/Fonts/Supplemental/Arial.ttf"),
        Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
        Path("C:/Windows/Fonts/arial.ttf"),
    ):
        if not path.is_file():
            continue
        try:
            face = TTFont("BBRELabels", str(path))
            pdfmetrics.registerFont(face)
            return face
        except (OSError, TTFError):
            continue
    return None


def _label_text(text):
    # An explicit code point is preferable to an indistinguishable black
    # square in a name. The UTF-8 export retains the original spelling.
    if text.isascii():
        return escape(text), False
    face = _unicode_face()
    if face:
        supported = face.face.charWidths
        chars = [c if ord(c) in supported else f"[U+{ord(c):04X}]" for c in text]
        safe = escape("".join(chars))
        return f'<font name="BBRELabels">{safe}</font>', any(len(c) > 1 for c in chars)
    chars = [c if c.isascii() else f"[U+{ord(c):04X}]" for c in text]
    return escape("".join(chars)), True


def pdf_bytes(pack):
    """A presentation copy. CSV carries individual exceptions and event details."""
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import letter
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.platypus import (
        SimpleDocTemplate,
        Paragraph,
        PageBreak,
        Spacer,
        LongTable,
        TableStyle,
    )

    output = BytesIO()
    doc = SimpleDocTemplate(
        output,
        pagesize=letter,
        leftMargin=34,
        rightMargin=34,
        topMargin=67,
        bottomMargin=50,
        title="BalancedBooksRE | Financial statements",
        author="BalancedBooksRE",
    )
    dark = colors.HexColor("#153944")
    muted = colors.HexColor("#49616B")
    teal = colors.HexColor("#07665D")
    light = colors.HexColor("#EEF4F4")
    accent = colors.HexColor("#995006")
    story = []
    compared = pack["comparison"] is not None
    headings = (
        ["USD", "Current", "Comparison", "Change"] if compared else ["USD", "Current"]
    )
    styles = {
        "title": ParagraphStyle(
            "title",
            fontName="Helvetica-Bold",
            fontSize=20,
            leading=24,
            textColor=dark,
            spaceAfter=8,
            keepWithNext=True,
        ),
        "head": ParagraphStyle(
            "head",
            fontName="Helvetica-Bold",
            fontSize=12,
            leading=16,
            textColor=teal,
            spaceBefore=9,
            spaceAfter=5,
            keepWithNext=True,
        ),
        "body": ParagraphStyle(
            "body",
            fontName="Helvetica",
            fontSize=9,
            leading=12,
            textColor=muted,
            spaceAfter=4,
        ),
        "label": ParagraphStyle(
            "label", fontName="Helvetica", fontSize=8.6, leading=10.8, textColor=dark
        ),
        "warn": ParagraphStyle(
            "warn",
            fontName="Helvetica-Bold",
            fontSize=9,
            leading=12,
            textColor=accent,
            spaceAfter=5,
        ),
    }

    missing_glyphs = False

    def para(message, key="body"):
        nonlocal missing_glyphs
        safe = "".join(c if c >= " " else " " for c in str(message))
        text, missing = _label_text(safe)
        missing_glyphs |= missing
        return Paragraph(text, styles[key])

    def interval(key):
        period = pack[key]
        return f"{period['start']} to {period['end']}"

    def chrome(canvas, document):
        canvas.saveState()
        canvas.setFillColor(dark)
        canvas.setFont("Helvetica-Bold", 11)
        canvas.drawString(40, 757, "BalancedBooksRE")
        canvas.setFont("Helvetica-Bold", 8)
        canvas.setFillColor(accent)
        canvas.drawRightString(572, 757, "PROVISIONAL  /  USD")
        canvas.setFillColor(muted)
        canvas.setFont("Helvetica", 8.5)
        canvas.drawString(40, 742, "Current   " + interval("current"))
        if compared:
            canvas.drawRightString(572, 742, "Comparison   " + interval("comparison"))
        canvas.setStrokeColor(teal)
        canvas.setLineWidth(0.7)
        canvas.line(40, 733, 572, 733)
        canvas.setFont("Helvetica", 8)
        canvas.setFillColor(muted)
        canvas.drawString(
            40, 28, pack["basis_label"] + "   /   Book " + pack["book_digest"][:12]
        )
        canvas.drawRightString(572, 28, f"Page {document.page}")
        canvas.restoreState()

    def table(items, *, label="USD"):
        data = [[label, *headings[1:]]]
        for name, value, old, delta in items:
            values = [value, old, delta] if compared else [value]
            data.append([para(name, "label"), *[_money(x) for x in values]])
        if len(data) == 1:
            story.append(para("No nonzero lines in this scope."))
            return
        widths = [229, 101, 101, 101] if compared else [390, 142]
        # Preserve all digits even when the balance spans 15 or more digits.
        from reportlab.pdfbase.pdfmetrics import stringWidth

        numeric_size = min(
            8.5,
            (widths[1] - 12)
            / max(
                1,
                max(
                    stringWidth(v, "Helvetica", 1) for row in data[1:] for v in row[1:]
                ),
            ),
        )
        tbl = LongTable(
            data, colWidths=widths, repeatRows=1, hAlign="LEFT", splitByRow=1
        )
        tbl.setStyle(
            TableStyle(
                [
                    ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                    ("BACKGROUND", (0, 0), (-1, 0), dark),
                    ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                    ("TEXTCOLOR", (1, 1), (-1, -1), dark),
                    ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, light]),
                    ("ALIGN", (1, 0), (-1, -1), "RIGHT"),
                    ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                    ("FONTSIZE", (0, 0), (-1, -1), 8.5),
                    ("FONTSIZE", (1, 1), (-1, -1), numeric_size),
                    ("LEADING", (0, 0), (-1, -1), 10),
                    ("TOPPADDING", (0, 0), (-1, -1), 3.5),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 3.5),
                    ("LINEBELOW", (0, -1), (-1, -1), 0.6, teal),
                ]
            )
        )
        story.append(tbl)

    story.append(para("Financial statements", "title"))
    if pack["property_name"]:
        story.append(para(pack["property_name"], "head"))
    story.append(para(pack["scope_label"] + "  /  " + pack["basis_label"]))
    members = pack["entities"]
    if len(members) <= 3:
        story.append(
            para("  |  ".join(f"{e['name']} (ID {e['entity_id']})" for e in members))
        )
    else:
        story.append(
            para(
                f"{len(members)} entities. See review notes for the reporting perimeter."
            )
        )
    story.append(
        para(
            "Balance sheet amounts are as of the period ends. Parentheses indicate negatives."
            + (" Change is current less comparison." if compared else "")
        )
    )
    for key in ("balance_sheet", "income_statement", "changes_in_equity", "cash_flows"):
        story.append(Spacer(1, 8))
        table(_figures(pack, key), label=TITLES[key])

    story.append(PageBreak())
    story.append(para("Review notes", "title"))
    for key in ("basis_reconciliation", "checks"):
        story.append(Spacer(1, 8))
        table(_figures(pack, key), label=TITLES[key])
    story.append(Spacer(1, 8))
    story.append(
        para(
            "Zero differences show arithmetic agreement. Check the available records, policies and open reviews before relying on these figures.",
            "warn",
        )
    )
    for label in ("current", "comparison"):
        period = pack[label]
        if not period:
            continue
        story.append(para(label.capitalize() + " period", "head"))
        story.append(
            para(
                f"{period['limitation_count']:,} review notes, {period['noncash_events']:,} noncash events, "
                f"{period['mixed_financing_events']:,} mixed financing candidates, {period['basis_adjustments']:,} basis adjustments "
                f"and {period['elimination_lines']:,} reciprocal elimination lines."
            )
        )
        if pack["group_id"] is not None:
            story.append(
                para(
                    f"Group adjustments through {period['end']} on this basis — {period['group_adjustments']:,}. "
                    "The detailed CSV identifies workpaper lines and linked cash events, including adjustments with no income effect."
                )
            )
        for note in period["limitations"]:
            story.append(para(note))
        if period["limitations_truncated"] or period["limitations_grouped"]:
            story.append(
                para("Additional review notes appear in the detailed CSV.", "warn")
            )
    story.append(
        para(
            "The noncash screen covers asset, project and debt entries without a linked cash posting. Review mixed financing separately. The detailed CSV includes event lines, basis adjustments and review notes."
        )
    )
    if len(members) > 3:
        story.append(para("Reporting perimeter", "head"))
        story.append(
            para("  |  ".join(f"{e['name']} (ID {e['entity_id']})" for e in members))
        )
    for section in ("balance_sheet", "income_statement"):
        lines = pack["sections"][section]
        if not lines:
            continue
        story.append(PageBreak())
        story.append(para(TITLES[section] + " detail", "title"))
        story.append(
            para(
                "Account lines use their natural balance. An absent line is shown as zero for that period. Check the coverage notes."
            )
        )
        for kind in dict.fromkeys(line["type"] for line in lines):
            title = {"cogs": "Cost of goods sold"}.get(kind, kind.capitalize())
            story.append(Spacer(1, 8))
            table(
                (
                    (
                        f"{r['entity_id']} / {r['account_id']}    {r['name']}",
                        r["current_cents"],
                        r["comparison_cents"],
                        r["change_cents"],
                    )
                    for r in lines
                    if r["type"] == kind
                ),
                label=title + "    /    Entity and account",
            )
    if missing_glyphs:
        story.insert(
            1,
            para(
                "Some names use [U+...] for characters unavailable on this computer. The CSV preserves the original spelling.",
                "warn",
            ),
        )
    doc.build(story, onFirstPage=chrome, onLaterPages=chrome)
    return output.getvalue()


def save_pack(folder: Path, pack, file_format):
    if file_format not in ("pdf", "csv"):
        fail("export_format", "Choose PDF or CSV")
    content = pdf_bytes(pack) if file_format == "pdf" else csv_bytes(pack)
    return save_content(
        folder, pack, file_format, content, "Statements", pack["current"]["end"]
    )


def save_content(folder, pack, file_format, content, prefix, end):
    """Publish complete, private report bytes to the app-controlled directory."""
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    if folder.is_symlink() or not folder.is_dir():
        fail(
            "export_location",
            "Choose a local Exports directory without a symbolic link",
        )
    name = f"{prefix}-{end}-{uuid.uuid4().hex}.{file_format}"
    path = folder / name
    fd, temp = tempfile.mkstemp(dir=folder, prefix=".statement-")
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(content)
        os.replace(temp, path)
    finally:
        Path(temp).unlink(missing_ok=True)
    return dict(
        book_digest=pack["book_digest"],
        basis=pack["basis"],
        file_format=file_format,
        path=str(path),
        bytes=len(content),
        sha256=sha256(content).hexdigest(),
        readiness=pack["readiness"],
        scope="Private local file. No journal or saved report run created.",
    )
