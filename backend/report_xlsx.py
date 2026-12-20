"""
backend/report_xlsx.py - Formatted Excel reports with the official City of Santa Rosa BAC header (openpyxl).

    data = official_xlsx("Procurement Monitoring Report", header, rows, money_cols=(5, 10),
                         filters=["Year: 2025", "Supplier: ABC Trading"], widths=[...], totals=True)

Layout (A4 landscape, fit to one page wide, header rows repeat on every printed page):
    Republic of the Philippines / Province of Laguna / CITY OF SANTA ROSA / BIDS AND AWARDS COMMITTEE
    report title, "Generated <date> | <n> records | filters", then the table (maroon header, borders,
    peso format, optional TOTAL row), then "Prepared by" and "Noted by" signature lines.
A city seal is placed top-left only when the file vendor/images/city-seal.png exists (the BAC supplies it).
Text that starts with = + - @ is stored as text, so it can never run as a formula.
"""

import io
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from clock import now_local

LETTERHEAD = ("Republic of the Philippines", "Province of Laguna", "CITY OF SANTA ROSA", "BIDS AND AWARDS COMMITTEE")
SEAL = Path(__file__).resolve().parent.parent / "vendor" / "images" / "city-seal.png"
MAROON = "A60E0D"
_thin = Side(style="thin", color="999999")
BORDER = Border(left=_thin, right=_thin, top=_thin, bottom=_thin)


def _safe(v):
    if isinstance(v, str):
        v = "".join(ch for ch in v if ch in "\t\n" or ord(ch) >= 32)
        if v[:1] in ("=", "+", "-", "@"):
            return " " + v                    # leading space: shown as text, never a formula
    return v


def add_sheet(wb, sheet_title, report_title, header, rows, *, money_cols=(), widths=None, filters=(), totals=False,
              signatures=True, first=False):
    ws = wb.active if first else wb.create_sheet()
    ws.title = (sheet_title or "Report")[:31]
    ncols = max(len(header), 4)
    last_col = get_column_letter(ncols)
    r = 1
    for i, line in enumerate(LETTERHEAD):
        ws.merge_cells(f"A{r}:{last_col}{r}")
        c = ws.cell(r, 1, line)
        c.alignment = Alignment(horizontal="center")
        c.font = Font(bold=i >= 2, size=13 if i == 2 else 11, color=MAROON if i == 2 else "000000")
        r += 1
    r += 1
    ws.merge_cells(f"A{r}:{last_col}{r}")
    c = ws.cell(r, 1, report_title.upper())
    c.font, c.alignment = Font(bold=True, size=12), Alignment(horizontal="center")
    r += 1
    info = f"Generated {now_local().strftime('%B %d, %Y %I:%M %p')}  |  {len(rows)} record(s)"
    info += "  |  " + ("; ".join(filters) if filters else "No filter (all records)")
    ws.merge_cells(f"A{r}:{last_col}{r}")
    c = ws.cell(r, 1, info)
    c.font, c.alignment = Font(italic=True, size=9, color="555555"), Alignment(horizontal="center")
    r += 2
    if SEAL.exists():
        try:
            from openpyxl.drawing.image import Image
            img = Image(str(SEAL))
            img.width = img.height = 64
            ws.add_image(img, "A1")
        except Exception:
            pass
    head_row = r
    for j, h in enumerate(header, start=1):
        c = ws.cell(r, j, h)
        c.font = Font(bold=True, color="FFFFFF", size=10)
        c.fill = PatternFill("solid", fgColor=MAROON)
        c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        c.border = BORDER
    ws.row_dimensions[r].height = 30
    for row in rows:
        r += 1
        for j, v in enumerate(row, start=1):
            if isinstance(v, Decimal):
                v = float(v)
            c = ws.cell(r, j, _safe(v))
            c.border = BORDER
            c.font = Font(size=10)
            c.alignment = Alignment(vertical="top", wrap_text=isinstance(v, str) and len(v) > 30)
            if (j - 1) in money_cols:
                c.number_format = "#,##0.00"
            elif isinstance(v, (date, datetime)):
                c.number_format = "yyyy-mm-dd"
    if totals and rows and money_cols:
        r += 1
        ws.cell(r, 1, "TOTAL").font = Font(bold=True)
        for j in range(1, len(header) + 1):
            ws.cell(r, j).border = BORDER
        for mc in money_cols:
            col = get_column_letter(mc + 1)
            c = ws.cell(r, mc + 1, f"=SUM({col}{head_row + 1}:{col}{r - 1})")
            c.number_format, c.font = "#,##0.00", Font(bold=True)
    for j in range(1, len(header) + 1):
        ws.column_dimensions[get_column_letter(j)].width = (widths[j - 1] if widths and j <= len(widths) else 18)
    ws.freeze_panes = ws.cell(head_row + 1, 1)
    if rows:
        ws.auto_filter.ref = f"A{head_row}:{get_column_letter(len(header))}{head_row + len(rows)}"
    if signatures:
        r += 3
        half = max(1, ncols // 2)
        for col, (label, role) in ((1, ("Prepared by:", "BAC Secretariat")),
                                   (half + 1, ("Noted by:", "BAC Chairperson"))):
            ws.cell(r, col, label).font = Font(size=10)
            ws.cell(r + 2, col, "______________________________")
            ws.cell(r + 3, col, role).font = Font(size=10, bold=True)
    ws.page_setup.orientation = "landscape"
    ws.page_setup.paperSize = ws.PAPERSIZE_A4
    ws.page_setup.fitToWidth, ws.page_setup.fitToHeight = 1, 0
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    ws.print_title_rows = f"{head_row}:{head_row}"
    ws.oddFooter.center.text = "Page &P of &N"
    return ws


def official_xlsx(report_title, header, rows, *, sheet_title=None, **kw):
    wb = Workbook()
    add_sheet(wb, sheet_title or report_title, report_title, header, rows, first=True, **kw)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def workbook_bytes(wb):
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
