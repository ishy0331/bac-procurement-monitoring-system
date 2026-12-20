"""
backend/reports_api.py - Procurement Monitoring Report (PMR) as an Excel workbook (READ-ONLY).

    GET /api/reports/pmr.xlsx            staff: the internal registry (same columns as the staff PMR CSV)
    GET /api/public/reports/pmr.xlsx     anyone: published records, public fields only (same as the public CSV)

The PDF version is produced in the browser (print-ready page -> "Save as PDF"), from the same records.
Built with report_xlsx.py (openpyxl): official City of Santa Rosa BAC header, filters used, signature lines.
Filters (query string): year, supplier, mode, category, status, q. Also: suppliers.xlsx, dashboard.xlsx, graph.xlsx.
"""

from datetime import date
from clock import today_local

from flask import Blueprint, Response, current_app, jsonify, request

from auth import require_role
from db import get_db_connection
from public_registry import fetch_public_registry
from registry import fetch_registry
from report_xlsx import add_sheet, official_xlsx, workbook_bytes

reports_bp = Blueprint("reports", __name__)

STAFF_ROLES = ("secretariat", "member", "admin")
XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

STAFF_HEADER = ["Procurement ID", "Project Title", "End-User Unit", "Mode of Procurement", "Category", "ABC (PHP)",
                "PhilGEPS Reference", "Bid Submission Deadline", "No. of Bids", "Bidder / Awardee",
                "Bid / Contract Amount (PHP)", "BAC Resolution", "Notice of Award", "Award Date", "Contract No.", "Status"]
PUBLIC_HEADER = ["Reference No.", "Project Title", "End-User Unit", "Mode of Procurement", "Category", "ABC (PHP)",
                 "Notice Type", "PhilGEPS Reference", "Bid Submission Deadline", "Status", "Awardee",
                 "Contract Amount (PHP)", "Notice of Award", "Award Date"]


def _send(name, data):
    return Response(data, mimetype=XLSX_MIME, headers={
        "Content-Disposition": f'attachment; filename="{name}"', "Cache-Control": "no-store"})


def _xlsx(name, title, header, rows, money_cols, widths, filters=()):
    return _send(name, official_xlsx(title, header, rows, sheet_title="PMR", money_cols=money_cols, widths=widths,
                                     filters=filters, totals=True))


def export_filters():
    """Filters from the query string: year, supplier, mode, category (class), status, q (title or reference).
    Returns (filter dict, readable labels for the report header)."""
    a = request.args
    f = {k: (a.get(k) or "").strip()[:120] for k in ("year", "supplier", "mode", "category", "status", "q")}
    f["year"] = int(f["year"]) if f["year"].isdigit() and 2000 <= int(f["year"]) <= 2100 else None
    names = {"year": "Year", "supplier": "Supplier", "mode": "Mode", "category": "Class", "status": "Status",
             "q": "Search"}
    labels = [f"{names[k]}: {v}" for k, v in f.items() if v]
    return f, labels


def apply_filters(records, f, supplier_field):
    def ok(r):
        if f["year"] and r.get("fiscalYear") != f["year"]:
            return False
        if f["supplier"] and f["supplier"].lower() not in (r.get(supplier_field) or "").lower():
            return False
        for k, field in (("mode", "mode"), ("category", "category"), ("status", "status")):
            if f[k] and (r.get(field) or "") != f[k]:
                return False
        if f["q"] and f["q"].lower() not in f"{r.get('id', '')} {r.get('title', '')}".lower():
            return False
        return True
    return [r for r in records if ok(r)]


def _load(fetch):
    conn = get_db_connection()
    try:
        return fetch(conn)
    finally:
        conn.close()


@reports_bp.route("/api/reports/pmr.xlsx", methods=["GET"])
@require_role(*STAFF_ROLES)
def staff_pmr_xlsx():
    try:
        records = _load(fetch_registry)
        f, labels = export_filters()
        records = apply_filters(records, f, "bidder")
    except Exception:
        current_app.logger.exception("PMR export failed")
        return jsonify({"status": "error", "message": "Could not build the PMR."}), 500
    rows = [[r["id"], r["title"], r["unit"], r["mode"], r["category"], r["abc"], r["philgeps"] or "",
             r["deadline"] or "", r["bids"] if r["bids"] is not None else "", r["bidder"] or "",
             r["bidAmount"] if r["bidAmount"] is not None else "", r["resolution"] or "", r["noa"] or "",
             r["awardDate"] or "", r.get("contractNo") or "", r["status"]] for r in records]
    return _xlsx(f"PMR_SantaRosa_{today_local().isoformat()}.xlsx", "Procurement Monitoring Report (Internal)",
                 STAFF_HEADER, rows, (5, 10), [16, 48, 26, 30, 16, 16, 18, 16, 10, 32, 18, 22, 22, 13, 18, 22], labels)


@reports_bp.route("/api/public/reports/pmr.xlsx", methods=["GET"])
def public_pmr_xlsx():
    try:
        records = _load(fetch_public_registry)
        f, labels = export_filters()
        records = apply_filters(records, f, "awardee")
    except Exception:
        current_app.logger.exception("Public PMR export failed")
        return jsonify({"status": "error", "message": "Could not build the PMR."}), 500
    rows = [[r["id"], r["title"], r["unit"], r["mode"], r["category"], r["abc"], r.get("noticeType") or "",
             r.get("philgeps") or "", r.get("deadline") or "", r["status"], r.get("awardee") or "",
             r["contractAmount"] if r.get("contractAmount") is not None else "", r.get("noa") or "",
             r.get("awardDate") or ""] for r in records]
    return _xlsx(f"PMR_SantaRosa_Public_{today_local().isoformat()}.xlsx", "Procurement Monitoring Report",
                 PUBLIC_HEADER, rows, (5, 11), [16, 48, 26, 30, 16, 16, 10, 18, 16, 22, 32, 18, 22, 13], labels)


@reports_bp.route("/api/reports/filter-options", methods=["GET"])
@require_role(*STAFF_ROLES)
def filter_options():
    """Values for the export filter dropdowns (from the registry)."""
    try:
        records = _load(fetch_registry)
    except Exception:
        current_app.logger.exception("Filter options failed")
        return jsonify({"status": "error", "message": "Could not load the filter options."}), 500
    def vals(k):
        return sorted({r.get(k) for r in records if r.get(k)}, key=str)
    return jsonify({"status": "success", "years": sorted(vals("fiscalYear"), reverse=True), "modes": vals("mode"),
                    "categories": vals("category"), "statuses": vals("status"), "suppliers": vals("bidder")})


@reports_bp.route("/api/reports/suppliers.xlsx", methods=["GET"])
@require_role(*STAFF_ROLES)
def suppliers_xlsx():
    """Detailed supplier summary: bids, awards, win rate, awarded value, share, savings (filters: year, supplier)."""
    from supplier_profile import build_summary
    f, labels = export_filters()
    conn = get_db_connection()
    try:
        rows = build_summary(conn.cursor(dictionary=True, buffered=True), f["year"], f["supplier"])
    except Exception:
        current_app.logger.exception("Supplier summary export failed")
        return jsonify({"status": "error", "message": "Could not build the supplier summary."}), 500
    finally:
        conn.close()
    data = official_xlsx("Detailed Summary of Suppliers",
                         ["Supplier", "Location", "Bids", "Awards", "Win Rate (%)", "Total Awarded (PHP)",
                          "Share of Awarded Value (%)", "Savings vs ABC (PHP)", "First Award", "Last Award"],
                         [[r["name"], r["location"], r["bids"], r["awards"], r["winRate"], r["value"], r["share"],
                           r["savings"], r["firstAward"], r["lastAward"]] for r in rows],
                         sheet_title="Suppliers", money_cols=(5, 7), widths=[44, 28, 8, 8, 10, 18, 12, 18, 12, 12],
                         filters=labels, totals=True)
    return _send(f"Supplier_Summary_{today_local().isoformat()}.xlsx", data)


@reports_bp.route("/api/reports/dashboard.xlsx", methods=["GET"])
@require_role(*STAFF_ROLES)
def dashboard_xlsx():
    """The dashboard figures as a formatted report (filter: year)."""
    from openpyxl import Workbook
    from dashboard_api import build_dashboard
    f, labels = export_filters()
    conn = get_db_connection()
    try:
        d = build_dashboard(conn.cursor(dictionary=True, buffered=True), year=f["year"])
    except Exception:
        current_app.logger.exception("Dashboard export failed")
        return jsonify({"status": "error", "message": "Could not build the dashboard report."}), 500
    finally:
        conn.close()
    k, t = d["kpis"], d["timeliness"]["avgDays"]
    labels = labels or ["All years"]
    wb = Workbook()
    add_sheet(wb, "Overview", "Procurement Monitoring Dashboard", ["Indicator", "Value"], [
        ["Tracked projects", k["tracked"]], ["Total ABC (PHP)", k["totalAbc"]], ["Awarded projects", k["awardedCount"]],
        ["Awarded value (PHP)", k["awardedValue"]], ["Savings vs ABC (PHP)", k["savings"]],
        ["Savings vs ABC (%)", k["savingsPct"] if k["savingsPct"] is not None else "-"],
        ["Average bids per notice", k["avgBids"] if k["avgBids"] is not None else "-"],
        ["Open for bidding", k["openNotices"]], ["Failed biddings", k["failed"]],
        ["Avg. days posting to deadline", t["postingToDeadline"]], ["Avg. days deadline to resolution", t["deadlineToResolution"]],
        ["Avg. days resolution to award", t["resolutionToAward"]], ["Avg. days award to contract", t["awardToContract"]],
        ["Avg. days posting to award", t["postingToAward"]],
        ["Supplier concentration (HHI)", d["concentration"]["hhi"] if d["concentration"]["hhi"] is not None else "-"],
    ], widths=[40, 24], filters=labels, first=True)
    add_sheet(wb, "Stages", "Projects by Procurement Stage", ["Stage", "Projects"],
              [[x["name"], x["count"]] for x in d["stages"]], widths=[34, 12], filters=labels, signatures=False)
    add_sheet(wb, "Suppliers", "Supplier Concentration (top suppliers by awarded value)",
              ["Supplier", "Awards", "Bids", "Awarded Value (PHP)", "Share (%)"],
              [[s["name"], s["awards"], s["bids"], s["value"], s["share"]] for s in d["suppliers"]],
              money_cols=(3,), widths=[48, 10, 10, 20, 10], filters=labels, signatures=False)
    flag_names = {"single_bid": "Single bid", "early_award": "Award before deadline", "not_lowest": "Not the lowest bid",
                  "high_share": "High supplier share", "shared_rep": "Shared representative"}
    add_sheet(wb, "Indicators", "Indicators for Review (not findings of wrongdoing)",
              ["Indicator", "Reference No.", "Project / Supplier", "Details"],
              [[flag_names.get(x["type"], x["type"]), x.get("id") or "-", x["title"], x["detail"]] for x in d["flags"]],
              widths=[24, 18, 50, 70], filters=labels, signatures=False)
    add_sheet(wb, "Follow-up", "Projects Needing Follow-up", ["Reference No.", "Project", "Status", "Days", "Issue"],
              [[x["id"], x["title"], x["status"], x["days"], x["issue"]] for x in d["timeliness"]["followUp"]],
              widths=[18, 50, 22, 8, 50], filters=labels, signatures=False)
    add_sheet(wb, "Monthly Awards", "Awards per Month", ["Month", "Awards", "Value (PHP)"],
              [[m["month"], m["count"], m["value"]] for m in d["monthly"]], money_cols=(2,), widths=[12, 10, 20],
              filters=labels, totals=True, signatures=False)
    return _send(f"Dashboard_SantaRosa_{today_local().isoformat()}.xlsx", workbook_bytes(wb))


@reports_bp.route("/api/reports/graph.xlsx", methods=["GET"])
@require_role(*STAFF_ROLES)
def graph_xlsx():
    """Knowledge graph extract as a formatted report: who bid on / won what (filters: year, supplier)."""
    from openpyxl import Workbook
    from graph_api import SOURCE_LABELS, fetch_sample_graph
    f, labels = export_filters()
    conn = get_db_connection()
    try:
        g = fetch_sample_graph(conn)
    except Exception:
        current_app.logger.exception("Graph export failed")
        return jsonify({"status": "error", "message": "Could not build the graph report."}), 500
    finally:
        conn.close()
    procs = {p["procurementId"]: p for p in g["procurements"] if not f["year"] or p["fiscalYear"] == f["year"]}
    sups = {s["supplierId"]: s for s in g["suppliers"]}
    term = (f["supplier"] or "").lower()
    keep_sup = {sid for sid, s in sups.items() if not term or term in s["name"].lower()}
    rel = []
    for b in g["bids"]:
        if b["procurementId"] in procs and b["supplierId"] in keep_sup:
            p = procs[b["procurementId"]]
            rel.append([sups[b["supplierId"]]["name"], "BID_ON", p["id"], p["title"], b["amount"], b["rank"], p["fiscalYear"]])
    for a in g["awards"]:
        if a["procurementId"] in procs and a["supplierId"] in keep_sup:
            p = procs[a["procurementId"]]
            rel.append([sups[a["supplierId"]]["name"], "AWARDED", p["id"], p["title"], a["amount"], None, p["fiscalYear"]])
    rel.sort(key=lambda r: (r[0], r[1], r[2]))
    used = {r[2] for r in rel}
    node_rows = [[p["id"], "Procurement", p["title"], p["mode"], p["abc"], p["status"], p["fiscalYear"],
                  SOURCE_LABELS.get(p["dataSource"], p["dataSource"])]
                 for p in procs.values() if not term or p["id"] in used]
    node_rows += [[f"SUP-{s['supplierId']}", "Supplier", s["name"], ", ".join(x for x in (s["city"], s["province"]) if x),
                   None, None, None, SOURCE_LABELS.get(s["dataSource"], s["dataSource"])]
                  for sid, s in sups.items() if sid in keep_sup]
    wb = Workbook()
    add_sheet(wb, "Relationships", "Knowledge Graph Extract - Supplier Relationships",
              ["Supplier", "Relationship", "Reference No.", "Procurement", "Amount (PHP)", "Bid Rank", "Year"],
              rel, money_cols=(4,), widths=[44, 14, 18, 60, 18, 10, 8], filters=labels, first=True)
    add_sheet(wb, "Nodes", "Knowledge Graph Extract - Entities",
              ["Node ID", "Type", "Name / Title", "Mode / Location", "ABC (PHP)", "Status", "Year", "Source"],
              node_rows, money_cols=(4,), widths=[18, 14, 60, 30, 18, 20, 8, 22], filters=labels, signatures=False)
    return _send(f"Knowledge_Graph_SantaRosa_{today_local().isoformat()}.xlsx", workbook_bytes(wb))
