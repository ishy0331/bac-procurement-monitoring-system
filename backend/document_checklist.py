"""
backend/document_checklist.py - Which award documents are on record, per project (READ-ONLY).

    GET /api/document-checklist?year=            signed-in BAC staff
    GET /api/reports/document-checklist.xlsx     the same list in Excel (filters: year, show, q)

Listed: projects that are Awarded, and projects Recommended for Award (their Notice of Award is still missing).
For each one, three documents:
    noa       Notice of Award
    contract  Contract, or the Purchase Order that serves as the contract
    ntp       Notice to Proceed (for goods: table goods_notices_to_proceed)
A document is ON RECORD when its number and date were recorded in the system, or its file was uploaded. It is MISSING
when neither was done. The answer says which of the two is there, because a recorded number is not the paper itself.
"""

from collections import defaultdict

from flask import Blueprint, Response, current_app, jsonify, request

from auth import require_role
from clock import today_local
from db import get_db_connection
from supplier_groups import load_groups

checklist_bp = Blueprint("document_checklist", __name__)

STAFF_ROLES = ("secretariat", "member", "admin")
DOCS = ("noa", "contract", "ntp")
DOC_LABELS = {"noa": "Notice of Award", "contract": "Contract / Purchase Order", "ntp": "Notice to Proceed"}
FILE_KIND = {"Notice of Award": "noa", "Contract": "contract", "Purchase Order": "contract", "Notice to Proceed": "ntp"}
SHOW = ("", "missing", "complete") + DOCS          # DOCS: only the projects where that document is missing

PROJECTS_SQL = """
SELECT procurement_id, reference_no, title, procurement_class, fiscal_year, status, data_source
FROM procurements
WHERE data_source IN ('sample', 'encoded', 'public') AND archived_at IS NULL
  AND status IN ('Awarded', 'Recommended for Award')
ORDER BY procurement_id DESC
"""


def is_missing_table(exc):
    return getattr(exc, "errno", None) == 1146


def optional_rows(cur, sql):
    """Rows of a table that is created by a migration, or None when that migration was not run yet."""
    try:
        cur.execute(sql)
        return cur.fetchall()
    except Exception as exc:
        if is_missing_table(exc):
            return None
        raise


def _day(value):
    return None if value is None else str(value)[:10]


def build_checklist(cur, year=None):
    cur.execute(PROJECTS_SQL)
    projects = cur.fetchall()
    years = sorted({p["fiscal_year"] for p in projects if p["fiscal_year"]}, reverse=True)
    projects = [p for p in projects if year is None or p["fiscal_year"] == year]
    groups = load_groups(cur)

    recorded, winners = defaultdict(dict), defaultdict(list)
    cur.execute("SELECT a.procurement_id, a.supplier_id, a.notice_no, a.award_date, c.contract_no, c.contract_date "
                "FROM award_notices a LEFT JOIN contracts c ON c.contract_id = a.contract_id ORDER BY a.award_id")
    for a in cur.fetchall():
        pid = a["procurement_id"]
        recorded[pid]["noa"] = {"no": a["notice_no"], "date": _day(a["award_date"])}
        if a["contract_no"]:
            recorded[pid]["contract"] = {"no": a["contract_no"], "date": _day(a["contract_date"])}
        name = groups.name(a["supplier_id"])
        if name not in winners[pid]:
            winners[pid].append(name)
    for r in optional_rows(cur, "SELECT procurement_id, doc_no, doc_date FROM implementation_docs "
                                "WHERE doc_type = 'NTP'") or []:
        recorded[r["procurement_id"]]["ntp"] = {"no": r["doc_no"], "date": _day(r["doc_date"])}
    goods_ntp = optional_rows(cur, "SELECT procurement_id, ntp_no, ntp_date FROM goods_notices_to_proceed")
    for r in goods_ntp or []:
        recorded[r["procurement_id"]]["ntp"] = {"no": r["ntp_no"], "date": _day(r["ntp_date"])}
    files = defaultdict(set)
    for r in optional_rows(cur, "SELECT procurement_id, doc_type FROM procurement_documents "
                                "WHERE deleted_at IS NULL") or []:
        if r["doc_type"] in FILE_KIND:
            files[r["procurement_id"]].add(FILE_KIND[r["doc_type"]])

    items = []
    for p in projects:
        pid = p["procurement_id"]
        docs = {}
        for d in DOCS:
            rec = recorded[pid].get(d)
            docs[d] = {"no": rec["no"] if rec else None, "date": rec["date"] if rec else None, "file": d in files[pid],
                       "onRecord": bool(rec) or d in files[pid]}
        items.append({"id": p["reference_no"], "title": p["title"], "category": p["procurement_class"],
                      "year": p["fiscal_year"], "status": p["status"], "supplier": "; ".join(winners[pid]), "docs": docs,
                      "missing": [d for d in DOCS if not docs[d]["onRecord"]]})
    counts = {d: sum(1 for i in items if d in i["missing"]) for d in DOCS}
    return {"items": items, "years": years, "year": year, "goodsNtpInstalled": goods_ntp is not None,
            "summary": {"projects": len(items), "complete": sum(1 for i in items if not i["missing"]), "missing": counts}}


def filter_items(items, show="", q=""):
    q = q.lower()
    return [i for i in items
            if (not show or (show == "missing" and i["missing"]) or (show == "complete" and not i["missing"])
                or show in i["missing"])
            and (not q or q in f"{i['id']} {i['title']} {i['supplier']}".lower())]


def _load():
    raw = (request.args.get("year") or "").strip()
    conn = get_db_connection()
    try:
        return build_checklist(conn.cursor(dictionary=True, buffered=True),
                               int(raw) if raw.isdigit() and 2000 <= int(raw) <= 2100 else None)
    finally:
        conn.close()


@checklist_bp.route("/api/document-checklist", methods=["GET"])
@require_role(*STAFF_ROLES)
def get_checklist():
    try:
        data = _load()
    except Exception:
        current_app.logger.exception("Document checklist failed")
        return jsonify({"status": "error", "message": "Could not load the list of award documents."}), 500
    response = jsonify({"status": "success", **data})
    response.headers["Cache-Control"] = "no-store"
    return response


def _cell(doc):
    if not doc["onRecord"]:
        return "MISSING"
    text = f"{doc['no']} ({doc['date']})" if doc["no"] else "File uploaded, number not recorded"
    return text + ("; file uploaded" if doc["no"] and doc["file"] else "")


@checklist_bp.route("/api/reports/document-checklist.xlsx", methods=["GET"])
@require_role(*STAFF_ROLES)
def checklist_xlsx():
    from report_xlsx import official_xlsx
    show = request.args.get("show", "")
    show = show if show in SHOW else ""
    q = (request.args.get("q") or "").strip()[:120]
    try:
        data = _load()
    except Exception:
        current_app.logger.exception("Document checklist export failed")
        return jsonify({"status": "error", "message": "Could not build the list of award documents."}), 500
    items = filter_items(data["items"], show, q)
    shown = {"missing": "with a missing document", "complete": "complete", **{d: "missing the " + DOC_LABELS[d] for d in DOCS}}
    labels = ([f"Year: {data['year']}"] if data["year"] else []) + ([f"Projects {shown[show]}"] if show else []) \
        + ([f"Search: {q}"] if q else [])
    body = official_xlsx("Award Documents on Record",
                         ["Reference No.", "Project Title", "Class", "Year", "Winning Supplier"]
                         + [DOC_LABELS[d] for d in DOCS] + ["Missing"],
                         [[i["id"], i["title"], i["category"], i["year"], i["supplier"]] + [_cell(i["docs"][d]) for d in DOCS]
                          + [len(i["missing"])] for i in items],
                         sheet_title="Award documents", widths=[18, 54, 16, 8, 34, 32, 32, 32, 10], filters=labels)
    return Response(body, mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", headers={
        "Content-Disposition": f'attachment; filename="Award_Documents_{today_local().isoformat()}.xlsx"',
        "Cache-Control": "no-store"})
