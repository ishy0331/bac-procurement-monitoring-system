"""
backend/app_plan_api.py - Annual Procurement Plan (APP): encoding and approval of planned procurements.

    GET  /api/app?fy=2026            all staff     APP lines of a fiscal year + totals
    POST /api/app                    Secretariat   new line (Draft)
    PUT  /api/app/<id>               Secretariat   edit a Draft or Rejected line (a Rejected line becomes Draft again)
    POST /api/app/<id>/submit        Secretariat   Draft -> Submitted (for BAC approval)
    POST /api/app/<id>/decision      BAC Member    Submitted -> Approved or Rejected (a reason is required to reject)
    POST /api/app/<id>/cancel        Secretariat   Draft / Submitted / Rejected / unused Approved line -> Cancelled (reason)

Why: RA 9184 IRR Sec. 7 - procurement must be in the approved APP. A procurement is started from an APPROVED line
(see procurement_api: appId). When the Super Admin switches on "require an approved APP line" (system setting
require_approved_app) no procurement can be created without one.

Same rules as the other write modules: one transaction per action, the row is locked first (SELECT ... FOR UPDATE),
the status is checked on the locked row, one activity_log row per action, the browser never chooses the status.
"""

import re
from decimal import Decimal

from flask import Blueprint, current_app, g, jsonify, request

from auth import require_role
from db import get_db_connection
from procurement_api import (ApiError, ValidationError, PROCUREMENT_CLASSES, RETRYABLE_ERRNOS, TEXT_LIMITS,
                             clean_amount, clean_text, json_error, log_activity, run_write)

app_plan_bp = Blueprint("app_plan", __name__)

STAFF_ROLES = ("secretariat", "member", "admin")
DRAFT, SUBMITTED, APPROVED, REJECTED, CANCELLED = "Draft", "Submitted", "Approved", "Rejected", "Cancelled"
BUDGET_CLASSES = ("MOOE", "CO")
CODE_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ./_-]{0,39}$")
MONTH_PATTERN = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")

_COLUMNS = ("a.app_id, a.fiscal_year, a.pap_code, a.title, a.end_user_unit, a.procurement_class, a.abc, "
            "a.fund_source, a.budget_class, a.early_procurement, a.sched_posting, a.sched_award, a.sched_contract, "
            "a.status, a.remarks, a.submitted_at, a.decided_at, a.decision_remarks, a.procurement_id, a.created_at, "
            "m.name AS mode_name, p.reference_no AS procurement_ref, p.status AS procurement_status, "
            "cu.full_name AS created_by_name, du.full_name AS decided_by_name")
_FROM = ("FROM annual_procurement_plan a JOIN procurement_modes m ON m.mode_id = a.mode_id "
         "LEFT JOIN procurements p ON p.procurement_id = a.procurement_id "
         "LEFT JOIN users cu ON cu.user_id = a.created_by LEFT JOIN users du ON du.user_id = a.decided_by")


def _dt(value):
    return value.strftime("%Y-%m-%d %H:%M") if hasattr(value, "strftime") else (str(value)[:16] if value else None)


def _line_json(r):
    return {"id": r["app_id"], "fiscalYear": r["fiscal_year"], "papCode": r["pap_code"], "title": r["title"],
            "unit": r["end_user_unit"], "category": r["procurement_class"], "mode": r["mode_name"],
            "abc": float(r["abc"]), "fundSource": r["fund_source"], "budgetClass": r["budget_class"],
            "early": bool(r["early_procurement"]), "schedPosting": r["sched_posting"],
            "schedAward": r["sched_award"], "schedContract": r["sched_contract"], "status": r["status"],
            "remarks": r["remarks"], "submittedAt": _dt(r["submitted_at"]), "decidedAt": _dt(r["decided_at"]),
            "decisionRemarks": r["decision_remarks"], "decidedBy": r["decided_by_name"],
            "createdBy": r["created_by_name"], "procurementRef": r["procurement_ref"],
            "procurementStatus": r["procurement_status"], "used": r["procurement_id"] is not None}


def _active_year(cur):
    cur.execute("SELECT setting_value FROM system_settings WHERE setting_key = 'active_fiscal_year'")
    row = cur.fetchone()
    value = str(row["setting_value"]).strip() if row and row["setting_value"] else ""
    return int(value) if value.isdigit() else None


def validate_line(payload, cur):
    """Check the form fields. Returns the cleaned values or raises ValidationError listing every problem."""
    errors = {}
    code = clean_text(payload, "papCode", errors, label="PAP code", max_len=40)
    if code and not CODE_PATTERN.match(code):
        errors["papCode"] = "PAP code may contain letters, numbers, spaces and . / _ - only."
    c = {
        "pap_code": code,
        "title": clean_text(payload, "title", errors, label="Project title", max_len=TEXT_LIMITS["title"]),
        "unit": clean_text(payload, "unit", errors, label="PMO / end-user", max_len=TEXT_LIMITS["unit"]),
        "abc": clean_amount(payload, "abc", errors, label="The ABC"),
        "fund": clean_text(payload, "fundSource", errors, label="Source of funds", max_len=80, required=False)
                or "General Fund",
        "remarks": clean_text(payload, "remarks", errors, label="Remarks", max_len=255, required=False),
    }
    category = payload.get("category")
    if category not in PROCUREMENT_CLASSES:
        errors["category"] = "Select Goods, Infrastructure or Consulting Services."
    c["category"] = category if category in PROCUREMENT_CLASSES else None
    budget = payload.get("budgetClass") or "MOOE"
    if budget not in BUDGET_CLASSES:
        errors["budgetClass"] = "Select MOOE or CO."
    c["budget"] = budget
    c["early"] = payload.get("early") is True
    for field, key in (("schedPosting", "posting"), ("schedAward", "award"), ("schedContract", "contract")):
        v = payload.get(field)
        if v in (None, ""):
            c[key] = None
        elif isinstance(v, str) and MONTH_PATTERN.match(v):
            c[key] = v
        else:
            errors[field] = "Enter a month as YYYY-MM."
            c[key] = None
    if not errors and c["posting"] and c["award"] and c["award"] < c["posting"]:
        errors["schedAward"] = "The planned award month cannot be before the planned posting month."
    if not errors and c["award"] and c["contract"] and c["contract"] < c["award"]:
        errors["schedContract"] = "The planned contract month cannot be before the planned award month."
    year = payload.get("fiscalYear")
    if year in (None, ""):
        year = _active_year(cur)
        if year is None:
            errors["fiscalYear"] = "The active fiscal year is not set. Ask the Super Admin."
    elif not (isinstance(year, int) and not isinstance(year, bool) and 2000 <= year <= 2100):
        errors["fiscalYear"] = "Enter a 4-digit fiscal year."
    c["year"] = year
    mode_name = clean_text(payload, "mode", errors, label="Mode of procurement", max_len=100)
    c["mode_id"] = None
    if mode_name:
        cur.execute("SELECT mode_id FROM procurement_modes WHERE name = %s", (mode_name,))
        row = cur.fetchone()
        if row is None:
            errors["mode"] = "Select a mode of procurement from the list."
        else:
            c["mode_id"] = row["mode_id"]
    if errors:
        raise ValidationError(errors)
    return c


def _lock_line(cur, app_id):
    cur.execute("SELECT app_id, fiscal_year, pap_code, title, status, procurement_id FROM annual_procurement_plan "
                "WHERE app_id = %s FOR UPDATE", (app_id,))
    row = cur.fetchone()
    if row is None:
        raise ApiError("APP line not found.", 404)
    return row


def _need_status(row, allowed, what):
    if row["status"] not in allowed:
        raise ApiError(f"{row['pap_code']} is '{row['status']}', so {what} is not possible. Reload the page. "
                       "Nothing was saved.", 409, code="wrong_status", currentStatus=row["status"])


def _respond(transaction, label, ok_status=200):
    try:
        result = run_write(transaction)
    except ValidationError as exc:
        return json_error("Please correct the highlighted fields. Nothing was saved.", 400, errors=exc.errors)
    except ApiError as exc:
        return json_error(exc.message, exc.status, **exc.extra)
    except Exception as exc:
        errno = getattr(exc, "errno", None)
        if errno in RETRYABLE_ERRNOS:
            return json_error("The system is busy. Please try again. Nothing was saved.", 503)
        if errno == 1062:
            return json_error("This PAP code is already used in that fiscal year. Nothing was saved.", 400,
                              errors={"papCode": "This PAP code is already used in that fiscal year."})
        if errno == 1146:
            return json_error("The APP table is not installed. Run: python backend\\migrate_round5.py", 503,
                              code="not_installed")
        current_app.logger.exception("APP action '%s' failed", label)
        return json_error(f"Could not save ({label}). Nothing was saved.", 500)
    body = {"status": "success", "message": result.pop("message")}
    body.update(result)
    return jsonify(body), ok_status


def _payload():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        raise ValidationError({"body": "Request body must be JSON."})
    return payload


def _fetch_line(cur, app_id):
    cur.execute(f"SELECT {_COLUMNS} {_FROM} WHERE a.app_id = %s", (app_id,))
    return _line_json(cur.fetchone())


@app_plan_bp.route("/api/app", methods=["GET"])
@require_role(*STAFF_ROLES)
def list_app():
    conn = get_db_connection()
    try:
        cur = conn.cursor(dictionary=True)
        year = request.args.get("fy", "").strip()
        if not year.isdigit():
            year = _active_year(cur)
        else:
            year = int(year)
        cur.execute(f"SELECT {_COLUMNS} {_FROM} WHERE a.fiscal_year = %s ORDER BY a.pap_code, a.app_id", (year,))
        lines = [_line_json(r) for r in cur.fetchall()]
        cur.execute("SELECT DISTINCT fiscal_year FROM annual_procurement_plan ORDER BY fiscal_year DESC")
        years = [r["fiscal_year"] for r in cur.fetchall()]
        cur.execute("SELECT setting_value FROM system_settings WHERE setting_key = 'require_approved_app'")
        row = cur.fetchone()
        required = bool(row and str(row["setting_value"]).strip() == "1")
    except Exception as exc:
        if getattr(exc, "errno", None) == 1146:
            return json_error("The APP table is not installed. Run: python backend\\migrate_round5.py", 503,
                              code="not_installed")
        current_app.logger.exception("APP list failed")
        return json_error("Could not load the Annual Procurement Plan.", 500)
    finally:
        conn.close()
    live = [l for l in lines if l["status"] != CANCELLED]
    totals = {s: round(sum(l["abc"] for l in lines if l["status"] == s), 2) for s in (DRAFT, SUBMITTED, APPROVED, REJECTED)}
    resp = jsonify({"status": "success", "fiscalYear": year, "years": years, "lines": lines,
                    "requireApprovedApp": required,
                    "counts": {s: sum(1 for l in lines if l["status"] == s)
                               for s in (DRAFT, SUBMITTED, APPROVED, REJECTED, CANCELLED)},
                    "totalAbc": round(sum(l["abc"] for l in live), 2), "approvedAbc": totals[APPROVED],
                    "byStatusAbc": totals})
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app_plan_bp.route("/api/app", methods=["POST"])
@require_role("secretariat")
def create_line():
    def tx(cur):
        c = validate_line(_payload(), cur)
        cur.execute("INSERT INTO annual_procurement_plan (fiscal_year, pap_code, title, end_user_unit, "
                    "procurement_class, mode_id, abc, fund_source, budget_class, early_procurement, sched_posting, "
                    "sched_award, sched_contract, status, remarks, created_by, updated_by) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'Draft', %s, %s, %s)",
                    (c["year"], c["pap_code"], c["title"], c["unit"], c["category"], c["mode_id"], c["abc"],
                     c["fund"], c["budget"], 1 if c["early"] else 0, c["posting"], c["award"], c["contract"],
                     c["remarks"], g.user["user_id"], g.user["user_id"]))
        app_id = cur.lastrowid
        log_activity(cur, "APP line created", f"{c['pap_code']} - {c['title']} (ABC {c['abc']:,.2f}, FY {c['year']}) "
                     "saved as Draft.", entity_id=app_id, entity_type="app")
        return {"message": f"{c['pap_code']} saved as Draft.", "line": _fetch_line(cur, app_id)}
    return _respond(tx, "APP line", 201)


@app_plan_bp.route("/api/app/<int:app_id>", methods=["PUT"])
@require_role("secretariat")
def edit_line(app_id):
    def tx(cur):
        payload = _payload()
        row = _lock_line(cur, app_id)
        _need_status(row, (DRAFT, REJECTED), "editing")
        c = validate_line(payload, cur)
        cur.execute("UPDATE annual_procurement_plan SET fiscal_year = %s, pap_code = %s, title = %s, "
                    "end_user_unit = %s, procurement_class = %s, mode_id = %s, abc = %s, fund_source = %s, "
                    "budget_class = %s, early_procurement = %s, sched_posting = %s, sched_award = %s, "
                    "sched_contract = %s, remarks = %s, status = 'Draft', decision_remarks = NULL, "
                    "submitted_at = NULL, decided_at = NULL, decided_by = NULL, updated_by = %s WHERE app_id = %s",
                    (c["year"], c["pap_code"], c["title"], c["unit"], c["category"], c["mode_id"], c["abc"],
                     c["fund"], c["budget"], 1 if c["early"] else 0, c["posting"], c["award"], c["contract"],
                     c["remarks"], g.user["user_id"], app_id))
        log_activity(cur, "APP line edited", f"{c['pap_code']} - {c['title']} (ABC {c['abc']:,.2f}); status Draft.",
                     entity_id=app_id, entity_type="app")
        return {"message": f"{c['pap_code']} updated (Draft).", "line": _fetch_line(cur, app_id)}
    return _respond(tx, "APP edit")


@app_plan_bp.route("/api/app/<int:app_id>/submit", methods=["POST"])
@require_role("secretariat")
def submit_line(app_id):
    def tx(cur):
        row = _lock_line(cur, app_id)
        _need_status(row, (DRAFT,), "submitting for approval")
        cur.execute("UPDATE annual_procurement_plan SET status = 'Submitted', submitted_at = NOW(), updated_by = %s "
                    "WHERE app_id = %s", (g.user["user_id"], app_id))
        log_activity(cur, "APP line submitted", f"{row['pap_code']} - {row['title']} submitted for BAC approval.",
                     entity_id=app_id, entity_type="app")
        return {"message": f"{row['pap_code']} submitted for approval.", "line": _fetch_line(cur, app_id)}
    return _respond(tx, "APP submit")


@app_plan_bp.route("/api/app/<int:app_id>/decision", methods=["POST"])
@require_role("member")
def decide_line(app_id):
    def tx(cur):
        payload = _payload()
        row = _lock_line(cur, app_id)
        _need_status(row, (SUBMITTED,), "approving or rejecting")
        errors = {}
        decision = payload.get("decision")
        if decision not in ("approve", "reject"):
            errors["decision"] = "Choose Approve or Reject."
        remarks = clean_text(payload, "remarks", errors, label="Reason", max_len=255, required=decision == "reject")
        if errors:
            raise ValidationError(errors)
        new = APPROVED if decision == "approve" else REJECTED
        cur.execute("UPDATE annual_procurement_plan SET status = %s, decided_by = %s, decided_at = NOW(), "
                    "decision_remarks = %s, updated_by = %s WHERE app_id = %s",
                    (new, g.user["user_id"], remarks, g.user["user_id"], app_id))
        log_activity(cur, f"APP line {new.lower()}", f"{row['pap_code']} - {row['title']} {new.lower()}"
                     + (f": {remarks}" if remarks else "."), entity_id=app_id, entity_type="app",
                     tone="ok" if new == APPROVED else "warn")
        return {"message": f"{row['pap_code']} {new.lower()}.", "line": _fetch_line(cur, app_id)}
    return _respond(tx, "APP decision")


@app_plan_bp.route("/api/app/<int:app_id>/cancel", methods=["POST"])
@require_role("secretariat")
def cancel_line(app_id):
    def tx(cur):
        payload = _payload()
        row = _lock_line(cur, app_id)
        _need_status(row, (DRAFT, SUBMITTED, REJECTED, APPROVED), "cancelling")
        if row["procurement_id"] is not None:
            raise ApiError(f"{row['pap_code']} already has a procurement. It cannot be cancelled here. "
                           "Nothing was saved.", 409, code="in_use")
        errors = {}
        reason = clean_text(payload, "reason", errors, label="Reason", max_len=255)
        if errors:
            raise ValidationError(errors)
        cur.execute("UPDATE annual_procurement_plan SET status = 'Cancelled', decision_remarks = %s, updated_by = %s "
                    "WHERE app_id = %s", (reason, g.user["user_id"], app_id))
        log_activity(cur, "APP line cancelled", f"{row['pap_code']} - {row['title']} cancelled: {reason}",
                     entity_id=app_id, entity_type="app", tone="warn")
        return {"message": f"{row['pap_code']} cancelled.", "line": _fetch_line(cur, app_id)}
    return _respond(tx, "APP cancel")


# ---- used by procurement_api when a procurement is started from an APP line -----------------------------------
def claim_for_procurement(cur, app_id, cleaned):
    """Lock the approved APP line, check the form matches it and that it is unused. Returns the line row.
    The caller then sets annual_procurement_plan.procurement_id (see procurement_api)."""
    cur.execute("SELECT a.app_id, a.pap_code, a.title, a.end_user_unit, a.procurement_class, a.abc, a.status, "
                "a.procurement_id, a.fiscal_year, m.name AS mode_name FROM annual_procurement_plan a "
                "JOIN procurement_modes m ON m.mode_id = a.mode_id WHERE a.app_id = %s FOR UPDATE", (app_id,))
    line = cur.fetchone()
    if line is None:
        raise ValidationError({"appId": "That APP line was not found."})
    if line["status"] != APPROVED:
        raise ValidationError({"appId": f"{line['pap_code']} is '{line['status']}'. Only an Approved APP line can "
                                        "be procured."})
    if line["procurement_id"] is not None:
        raise ValidationError({"appId": f"{line['pap_code']} already has a procurement."})
    diffs = []
    if cleaned["title"] != line["title"]:
        diffs.append("title")
    if cleaned["unit"] != line["end_user_unit"]:
        diffs.append("end-user unit")
    if cleaned["category"] != line["procurement_class"]:
        diffs.append("category")
    if cleaned["mode"] != line["mode_name"]:
        diffs.append("mode of procurement")
    if Decimal(str(cleaned["abc"])) != Decimal(str(line["abc"])):
        diffs.append("ABC")
    if diffs:
        raise ValidationError({"appId": "The form differs from the approved APP line (" + ", ".join(diffs) +
                                        "). Change the APP line (and get it approved again) instead."})
    return line
