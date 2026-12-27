"""
backend/pmr_gppb.py - Procurement Monitoring Report in the layout of the GPPB-prescribed PMR form.

    GET /api/reports/pmr-gppb.xlsx?fy=2026&asOf=2026-12-31      staff (Secretariat, BAC Member, Super Admin)

One workbook, two sheets as GPPB publishes them: "Goods and Services" (Goods + Consulting Services) and
"Infrastructure". Each sheet has the form's columns - Code (PAP), Procurement Project, PMO/End-User, Early Procurement
Activity, Mode of Procurement, the Actual Procurement Activity dates (Pre-Proc Conference ... Inspection & Acceptance),
Source of Funds, ABC and Contract Cost split into Total / MOOE / CO, the observers' columns and Remarks - grouped in the
form's sections (Completed, Ongoing, Failed, Cancelled, Ongoing contract implementation), then the total budget, total
contract price and savings, and the Prepared / Recommended / Approved signature lines.

What the system does not record stays BLANK (it is not invented): Pre-Procurement Conference, Pre-bid Conference,
Eligibility Check, Bid Evaluation and Post-Qualification dates, and everything about invited observers. Fill these in by
hand before the report is signed. The layout follows GPPB's Revised PMR form (GPPB Resolution 08-2017 / Circular 03-2017
and the GPPB-TSO's published PMR); check it against the official template your office uses.

"As of" date: an activity dated after it is treated as not yet happened, so the report can be run "as of June 30" or
"as of December 31".
"""

import io
import re
import zipfile
from datetime import date
from decimal import Decimal
from xml.sax.saxutils import escape

from flask import Blueprint, Response, current_app, jsonify, request

from auth import require_role
from clock import today_local
from db import get_db_connection

pmr_gppb_bp = Blueprint("pmr_gppb", __name__)

XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
SCOPES = (("Goods and Services", ("Goods", "Consulting Services")), ("Infrastructure", ("Infrastructure",)))

# column index (0-based) -> header; the form's two header rows are built from GROUPS and LEAVES
LEAVES = ["Code (PAP)", "Procurement Project", "PMO / End-User", "Is this an Early Procurement Activity?",
          "Mode of Procurement",
          "Pre-Proc Conference", "Ads/Post of IB", "Pre-bid Conf", "Eligibility Check", "Sub/Open of Bids",
          "Bid Evaluation", "Post Qual", "Date of BAC Resolution Recommending Award", "Notice of Award",
          "Contract Signing", "Notice to Proceed", "Delivery / Completion", "Inspection & Acceptance",
          "Source of Funds", "Total", "MOOE", "CO", "Total", "MOOE", "CO",
          "Pre-bid Conf", "Eligibility Check", "Sub/Open of Bids", "Bid Evaluation", "Post Qual",
          "Delivery / Completion / Acceptance (if applicable)",
          "List of Invited Observers", "Remarks (explaining changes from the APP)"]
GROUPS = [(5, 17, "Actual Procurement Activity"), (19, 21, "ABC (PhP)"), (22, 24, "Contract Cost (PhP)"),
          (25, 30, "Date of Receipt of Invitation to Observers")]
NCOLS = len(LEAVES)
WIDTHS = [14, 40, 22, 12, 22] + [12] * 13 + [18, 15, 14, 14, 15, 14, 14] + [12] * 5 + [22, 24, 30]
MONEY_COLS = (19, 20, 21, 22, 23, 24)

# styles (cellXfs index)
S_NORMAL, S_HEAD, S_TEXT, S_MONEY, S_CENTER, S_SECTION, S_TITLE, S_BOLD, S_BOLDMONEY, S_SMALL = range(10)


def _col(n):
    s = ""
    n += 1
    while n:
        n, r = divmod(n - 1, 26)
        s = chr(65 + r) + s
    return s


def _clean(text):
    return "".join(ch for ch in str(text) if ch in "\t\n\r" or ord(ch) >= 32)


class Sheet:
    def __init__(self, name):
        self.name = name
        self.rows = {}
        self.merges = []
        self.heights = {}

    def put(self, r, c, value, style=S_TEXT):
        self.rows.setdefault(r, {})[c] = (value, style)

    def merge(self, r1, c1, r2, c2):
        self.merges.append(f"{_col(c1)}{r1}:{_col(c2)}{r2}")

    def xml(self):
        out = []
        for r in sorted(self.rows):
            cells = []
            for c in sorted(self.rows[r]):
                v, st = self.rows[r][c]
                ref = f"{_col(c)}{r}"
                if v is None or v == "":
                    cells.append(f'<c r="{ref}" s="{st}"/>')
                elif isinstance(v, (int, float, Decimal)) and not isinstance(v, bool):
                    cells.append(f'<c r="{ref}" s="{st}"><v>{v}</v></c>')
                else:
                    cells.append(f'<c r="{ref}" s="{st}" t="inlineStr"><is><t xml:space="preserve">'
                                 f'{escape(_clean(v))}</t></is></c>')
            h = f' ht="{self.heights[r]}" customHeight="1"' if r in self.heights else ""
            out.append(f'<row r="{r}"{h}>{"".join(cells)}</row>')
        cols = "".join(f'<col min="{i + 1}" max="{i + 1}" width="{w}" customWidth="1"/>' for i, w in enumerate(WIDTHS))
        merges = (f'<mergeCells count="{len(self.merges)}">' + "".join(f'<mergeCell ref="{m}"/>' for m in self.merges)
                  + "</mergeCells>") if self.merges else ""
        return ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                '<sheetPr><pageSetUpPr fitToPage="1"/></sheetPr>'
                '<sheetViews><sheetView workbookViewId="0" zoomScale="85"/></sheetViews>'
                f'<cols>{cols}</cols><sheetData>{"".join(out)}</sheetData>{merges}'
                '<pageMargins left="0.4" right="0.4" top="0.5" bottom="0.5" header="0.3" footer="0.3"/>'
                '<pageSetup paperSize="5" orientation="landscape" fitToWidth="1" fitToHeight="0"/></worksheet>')


STYLES = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
          '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
          '<numFmts count="1"><numFmt numFmtId="164" formatCode="#,##0.00"/></numFmts>'
          '<fonts count="4"><font><sz val="9"/><name val="Arial"/></font><font><b/><sz val="9"/><name val="Arial"/></font>'
          '<font><b/><sz val="12"/><name val="Arial"/></font><font><sz val="8"/><i/><name val="Arial"/></font></fonts>'
          '<fills count="4"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill>'
          '<fill><patternFill patternType="solid"><fgColor rgb="FFD9D9D9"/><bgColor indexed="64"/></patternFill></fill>'
          '<fill><patternFill patternType="solid"><fgColor rgb="FFF2F2F2"/><bgColor indexed="64"/></patternFill></fill></fills>'
          '<borders count="2"><border><left/><right/><top/><bottom/><diagonal/></border>'
          '<border><left style="thin"><color auto="1"/></left><right style="thin"><color auto="1"/></right>'
          '<top style="thin"><color auto="1"/></top><bottom style="thin"><color auto="1"/></bottom><diagonal/></border></borders>'
          '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
          '<cellXfs count="10">'
          '<xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>'                                    # 0 normal
          '<xf numFmtId="0" fontId="1" fillId="2" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1"><alignment horizontal="center" vertical="center" wrapText="1"/></xf>'  # 1 head
          '<xf numFmtId="0" fontId="0" fillId="0" borderId="1" xfId="0" applyBorder="1" applyAlignment="1"><alignment vertical="top" wrapText="1"/></xf>'  # 2 text
          '<xf numFmtId="164" fontId="0" fillId="0" borderId="1" xfId="0" applyNumberFormat="1" applyBorder="1" applyAlignment="1"><alignment vertical="top"/></xf>'  # 3 money
          '<xf numFmtId="0" fontId="0" fillId="0" borderId="1" xfId="0" applyBorder="1" applyAlignment="1"><alignment horizontal="center" vertical="top" wrapText="1"/></xf>'  # 4 center
          '<xf numFmtId="0" fontId="1" fillId="3" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1"/>'  # 5 section
          '<xf numFmtId="0" fontId="2" fillId="0" borderId="0" xfId="0" applyFont="1" applyAlignment="1"><alignment horizontal="center"/></xf>'  # 6 title
          '<xf numFmtId="0" fontId="1" fillId="0" borderId="0" xfId="0" applyFont="1"/>'                      # 7 bold
          '<xf numFmtId="164" fontId="1" fillId="0" borderId="0" xfId="0" applyNumberFormat="1" applyFont="1"/>'  # 8 bold money
          '<xf numFmtId="0" fontId="3" fillId="0" borderId="0" xfId="0" applyFont="1" applyAlignment="1"><alignment wrapText="1" vertical="top"/></xf>'  # 9 small note
          '</cellXfs><cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles></styleSheet>')


def build_workbook(sheets):
    n = len(sheets)
    ct = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
          '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
          '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
          '<Default Extension="xml" ContentType="application/xml"/>'
          '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
          '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
          + "".join(f'<Override PartName="/xl/worksheets/sheet{i + 1}.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>' for i in range(n))
          + '</Types>')
    wb = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
          '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
          'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets>'
          + "".join(f'<sheet name="{escape(s.name[:31])}" sheetId="{i + 1}" r:id="rId{i + 1}"/>' for i, s in enumerate(sheets))
          + '</sheets></workbook>')
    rels = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            + "".join(f'<Relationship Id="rId{i + 1}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet{i + 1}.xml"/>' for i in range(n))
            + f'<Relationship Id="rId{n + 1}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
            '</Relationships>')
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", ct)
        z.writestr("_rels/.rels", '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                   '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                   '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/></Relationships>')
        z.writestr("xl/workbook.xml", wb)
        z.writestr("xl/_rels/workbook.xml.rels", rels)
        z.writestr("xl/styles.xml", STYLES)
        for i, s in enumerate(sheets):
            z.writestr(f"xl/worksheets/sheet{i + 1}.xml", s.xml())
    return buf.getvalue()


# ---------------------------------------------------------------------------
# Data
# ---------------------------------------------------------------------------
def _d(value):
    if value is None:
        return None
    if hasattr(value, "date") and callable(value.date):
        value = value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def _num(value):
    return float(value) if value is not None else None


def _on_or_before(value, asof):
    """The date if it already happened by the 'as of' date, else None (treated as not yet done)."""
    d = _d(value)
    return d if d is not None and d <= asof else None


def collect(cur, fy, asof):
    """All City procurements of fiscal year `fy`, with the dates the PMR needs, plus cancelled APP lines."""
    cur.execute("SELECT p.procurement_id, p.reference_no, p.title, p.end_user_unit, p.procurement_class, p.abc, "
                "p.status, m.name AS mode_name FROM procurements p JOIN procurement_modes m ON m.mode_id = p.mode_id "
                "WHERE p.fiscal_year = %s AND p.data_source IN ('sample', 'encoded', 'public') AND p.archived_at IS NULL "
                "ORDER BY p.reference_no", (fy,))
    procs = cur.fetchall()
    ids = [p["procurement_id"] for p in procs]
    by = {"ntp": {}, "notice": {}, "res": {}, "award": {}, "impl": {}, "app": {}}
    if ids:
        marks = ", ".join(["%s"] * len(ids))
        cur.execute(f"SELECT procurement_id, notice_id, published_date, submission_deadline FROM bid_notices "
                    f"WHERE procurement_id IN ({marks}) ORDER BY notice_id", tuple(ids))
        for r in cur.fetchall():
            by["notice"][r["procurement_id"]] = r                       # last one wins = latest notice
        cur.execute(f"SELECT procurement_id, recommendation, resolution_date FROM bac_resolutions "
                    f"WHERE procurement_id IN ({marks}) ORDER BY resolution_id", tuple(ids))
        for r in cur.fetchall():
            if _on_or_before(r["resolution_date"], asof) or r["resolution_date"] is None:
                by["res"][r["procurement_id"]] = r                      # latest resolution on the 'as of' date
        cur.execute(f"SELECT a.procurement_id, a.notice_no, a.award_date, a.awarded_amount, c.contract_date "
                    f"FROM award_notices a LEFT JOIN contracts c ON c.contract_id = a.contract_id "
                    f"WHERE a.procurement_id IN ({marks}) ORDER BY a.award_id", tuple(ids))
        for r in cur.fetchall():                                        # an award in lots: add the amounts
            earlier = by["award"].get(r["procurement_id"])
            by["award"][r["procurement_id"]] = dict(r, awarded_amount=(_num(r["awarded_amount"]) or 0)
                                                    + (earlier["awarded_amount"] if earlier else 0))
        for table, key, sql in (
                ("implementation_docs", "impl", f"SELECT procurement_id, doc_type, doc_no, doc_date, delivery_date, "
                 f"accepted_date FROM implementation_docs WHERE procurement_id IN ({marks})"),
                ("goods_notices_to_proceed", "ntp", f"SELECT procurement_id, ntp_no, ntp_date "
                 f"FROM goods_notices_to_proceed WHERE procurement_id IN ({marks})"),
                ("annual_procurement_plan", "app", f"SELECT procurement_id, pap_code, fund_source, budget_class, "
                 f"early_procurement, abc FROM annual_procurement_plan WHERE procurement_id IN ({marks})")):
            try:
                cur.execute(sql, tuple(ids))
                for r in cur.fetchall():
                    by[key][r["procurement_id"]] = r
            except Exception as exc:                                    # round-5 tables not installed yet
                if getattr(exc, "errno", None) != 1146:
                    raise
    rows = []
    for p in procs:
        pid = p["procurement_id"]
        n, res, aw, im, ap = (by["notice"].get(pid), by["res"].get(pid), by["award"].get(pid), by["impl"].get(pid),
                              by["app"].get(pid))
        posted = _on_or_before(n["published_date"], asof) if n else None
        opened = _on_or_before(n["submission_deadline"], asof) if n else None
        res_date = _on_or_before(res["resolution_date"], asof) if res else None
        noa = _on_or_before(aw["award_date"], asof) if aw else None
        contract = _on_or_before(aw["contract_date"], asof) if aw else None
        order = _on_or_before(im["doc_date"], asof) if im else None
        gntp = by["ntp"].get(pid)
        ntp = _on_or_before(gntp["ntp_date"], asof) if gntp else order
        delivered = _on_or_before(im["delivery_date"], asof) if im else None
        accepted = _on_or_before(im["accepted_date"], asof) if im else None
        # Failed: declared by a resolution that a later posting has not replaced, or imported as failed from PhilGEPS
        # (no resolution on file). A re-posted project is ongoing again from the date of its new notice.
        declared = bool(res and res["recommendation"] == "FAIL" and res_date)
        if declared and p["status"] != "Failed Bidding" and posted and posted >= res_date:
            declared, res_date = False, None
        failed = declared or (p["status"] == "Failed Bidding" and res is None)
        if failed:
            section = "failed"
        elif noa and contract:
            section = "completed"
        else:
            section = "ongoing"
        remarks = []
        if ap is not None and _num(ap["abc"]) is not None and abs(_num(ap["abc"]) - _num(p["abc"])) > 0.005:
            remarks.append(f"ABC changed from APP ({_num(ap['abc']):,.2f})")
        if failed:
            remarks.append("Failure of bidding")
        if im is not None and im["doc_type"] == "PO":
            remarks.append(f"Purchase Order {im['doc_no']}" + (" (date shown under Notice to Proceed)"
                                                                if order and ntp is order else ""))
        cost = _num(aw["awarded_amount"]) if aw and noa else None
        rows.append({"section": section, "impl_ongoing": bool(section == "completed" and ntp and not accepted),
                     "code": ap["pap_code"] if ap else p["reference_no"], "title": p["title"], "unit": p["end_user_unit"],
                     "early": "Yes" if ap is not None and ap["early_procurement"] else "No",
                     "mode": p["mode_name"], "cls": p["procurement_class"],
                     "dates": [None, posted, None, None, opened, None, None, res_date, noa, contract, ntp, delivered,
                               accepted],
                     "fund": ap["fund_source"] if ap else "", "budget": ap["budget_class"] if ap else None,
                     "abc": _num(p["abc"]), "cost": cost, "remarks": "; ".join(remarks)})
    cancelled = []
    try:
        cur.execute("SELECT a.pap_code, a.title, a.end_user_unit, a.procurement_class, a.abc, a.fund_source, "
                    "a.budget_class, a.early_procurement, a.decision_remarks, m.name AS mode_name "
                    "FROM annual_procurement_plan a JOIN procurement_modes m ON m.mode_id = a.mode_id "
                    "WHERE a.fiscal_year = %s AND a.status = 'Cancelled' AND a.procurement_id IS NULL "
                    "ORDER BY a.pap_code", (fy,))
        for a in cur.fetchall():
            cancelled.append({"section": "cancelled", "impl_ongoing": False, "code": a["pap_code"], "title": a["title"],
                              "unit": a["end_user_unit"], "early": "Yes" if a["early_procurement"] else "No",
                              "mode": a["mode_name"], "cls": a["procurement_class"], "dates": [None] * 13,
                              "fund": a["fund_source"], "budget": a["budget_class"], "abc": _num(a["abc"]),
                              "cost": None, "remarks": "Cancelled: " + (a["decision_remarks"] or "")})
    except Exception as exc:
        if getattr(exc, "errno", None) != 1146:
            raise
    return rows + cancelled


def _entity_name(cur):
    cur.execute("SELECT e.name FROM system_settings s JOIN procuring_entities e ON e.entity_id = "
                "CAST(s.setting_value AS UNSIGNED) WHERE s.setting_key = 'home_procuring_entity_id'")
    row = cur.fetchone()
    return row["name"] if row else "(procuring entity not configured)"


# ---------------------------------------------------------------------------
# Sheet layout
# ---------------------------------------------------------------------------
SECTION_TITLES = {"completed": "Completed {fy} Procurement Activities", "ongoing": "Ongoing {fy} Procurement Activities",
                  "failed": "Failed {fy} Procurement Activities", "cancelled": "Cancelled {fy} Procurement Activities",
                  "impl": "Ongoing {fy} Contract Implementation"}


def _data_row(sh, r, x):
    vals = [x["code"], x["title"], x["unit"], x["early"], x["mode"]]
    for c, v in enumerate(vals):
        sh.put(r, c, v, S_CENTER if c == 3 else S_TEXT)
    for i, d in enumerate(x["dates"]):
        sh.put(r, 5 + i, d.isoformat() if d else "", S_CENTER)
    sh.put(r, 18, x["fund"], S_TEXT)
    for base, amount in ((19, x["abc"]), (22, x["cost"])):
        sh.put(r, base, amount, S_MONEY)
        sh.put(r, base + 1, amount if x["budget"] == "MOOE" else None, S_MONEY)
        sh.put(r, base + 2, amount if x["budget"] == "CO" else None, S_MONEY)
    for c in range(25, 31):
        sh.put(r, c, "", S_CENTER)
    sh.put(r, 31, "", S_TEXT)
    sh.put(r, 32, x["remarks"], S_TEXT)


def build_sheet(name, entity, fy, asof, rows):
    sh = Sheet(name)
    sh.put(1, 0, "Annex \"A\"", S_BOLD)
    sh.put(2, 0, entity, S_TITLE); sh.merge(2, 0, 2, NCOLS - 1)
    sh.put(3, 0, f"Procurement Monitoring Report as of {asof.strftime('%B %d, %Y')}  -  {name}  -  FY {fy}", S_TITLE)
    sh.merge(3, 0, 3, NCOLS - 1)
    # two header rows
    hr1, hr2 = 5, 6
    grouped = set()
    for a, b, label in GROUPS:
        sh.put(hr1, a, label, S_HEAD)
        for c in range(a + 1, b + 1):
            sh.put(hr1, c, "", S_HEAD)
        sh.merge(hr1, a, hr1, b)
        grouped.update(range(a, b + 1))
        for c in range(a, b + 1):
            sh.put(hr2, c, LEAVES[c], S_HEAD)
    for c in range(NCOLS):
        if c not in grouped:
            sh.put(hr1, c, LEAVES[c], S_HEAD)
            sh.put(hr2, c, "", S_HEAD)
            sh.merge(hr1, c, hr2, c)
    sh.heights[hr1], sh.heights[hr2] = 30, 54
    r = hr2 + 1
    mine = [x for x in rows]
    totals = {"abc": 0.0, "cost": 0.0, "abc_awarded": 0.0}
    sections = (("completed", [x for x in mine if x["section"] == "completed"]),
                ("ongoing", [x for x in mine if x["section"] == "ongoing"]),
                ("failed", [x for x in mine if x["section"] == "failed"]),
                ("cancelled", [x for x in mine if x["section"] == "cancelled"]),
                ("impl", [x for x in mine if x["impl_ongoing"]]))
    for key, items in sections:
        sh.put(r, 0, SECTION_TITLES[key].format(fy=fy), S_SECTION)
        for c in range(1, NCOLS):
            sh.put(r, c, "", S_SECTION)
        sh.merge(r, 0, r, NCOLS - 1)
        r += 1
        if not items:
            sh.put(r, 0, "None", S_TEXT)
            for c in range(1, NCOLS):
                sh.put(r, c, "", S_TEXT)
            r += 1
        for x in items:
            _data_row(sh, r, x)
            r += 1
            if key != "impl":                                  # the contract-implementation list repeats rows
                totals["abc"] += x["abc"] or 0
                totals["cost"] += x["cost"] or 0
                if x["cost"] is not None:
                    totals["abc_awarded"] += x["abc"] or 0
    r += 1
    sh.put(r, 1, "Total Allotted Budget of Procurement Activities", S_BOLD); sh.put(r, 5, totals["abc"], S_BOLDMONEY); r += 1
    sh.put(r, 1, "Total Contract Price of Procurement Activities Conducted", S_BOLD); sh.put(r, 5, totals["cost"], S_BOLDMONEY); r += 1
    sh.put(r, 1, "Allotted Budget of the Awarded Activities", S_BOLD); sh.put(r, 5, totals["abc_awarded"], S_BOLDMONEY); r += 1
    sh.put(r, 1, "Total Savings (Allotted Budget of the Awarded Activities - Total Contract Price)", S_BOLD)
    sh.put(r, 5, totals["abc_awarded"] - totals["cost"], S_BOLDMONEY); r += 1
    sh.put(r, 1, "Contract price and savings count only activities whose Notice of Award was issued by the 'as of' "
                 "date. Activities with no award yet are not counted as savings.", S_SMALL)
    sh.merge(r, 1, r, 12); sh.heights[r] = 24
    r += 2
    for label, role in (("Prepared by:", "BAC Secretariat Head"), ("Recommended for Approval by:", "BAC Chairperson"),
                        ("Approved:", "Head of the Procuring Entity")):
        sh.put(r, 1, label, S_BOLD)
        sh.put(r + 2, 1, "______________________________", S_NORMAL)
        sh.put(r + 3, 1, role, S_NORMAL)
        r += 5
    sh.put(r, 1, "Blank columns (Pre-Proc Conference, Pre-bid Conf, Eligibility Check, Bid Evaluation, Post Qual, "
                 "observers) are not recorded by the system; complete them by hand before signing.", S_SMALL)
    sh.merge(r, 1, r, 12); sh.heights[r] = 24
    return sh


def build_pmr(cur, fy, asof):
    entity = _entity_name(cur)
    rows = collect(cur, fy, asof)
    sheets = [build_sheet(label, entity, fy, asof, [x for x in rows if x["cls"] in classes]) for label, classes in SCOPES]
    return build_workbook(sheets), len(rows)


@pmr_gppb_bp.route("/api/reports/pmr-gppb.xlsx", methods=["GET"])
@require_role("secretariat", "member", "admin")
def pmr_gppb_xlsx():
    fy_raw = request.args.get("fy", "").strip()
    asof_raw = request.args.get("asOf", "").strip()
    try:
        asof = date.fromisoformat(asof_raw) if asof_raw else today_local()
    except ValueError:
        return jsonify({"status": "error", "message": "asOf must be a date (YYYY-MM-DD)."}), 400
    if fy_raw and not re.fullmatch(r"20\d{2}", fy_raw):
        return jsonify({"status": "error", "message": "fy must be a 4-digit year."}), 400
    conn = get_db_connection()
    try:
        cur = conn.cursor(dictionary=True)
        if not fy_raw:
            cur.execute("SELECT setting_value FROM system_settings WHERE setting_key = 'active_fiscal_year'")
            row = cur.fetchone()
            fy_raw = str(row["setting_value"]).strip() if row else str(asof.year)
        data, count = build_pmr(cur, int(fy_raw), asof)
    except Exception:
        current_app.logger.exception("GPPB PMR export failed")
        return jsonify({"status": "error", "message": "Could not build the PMR."}), 500
    finally:
        conn.close()
    return Response(data, mimetype=XLSX_MIME, headers={
        "Content-Disposition": f'attachment; filename="PMR_GPPB_FY{fy_raw}_asof_{asof.isoformat()}.xlsx"',
        "Cache-Control": "no-store"})
