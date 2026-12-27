"""
backend/corrections_api.py - "Correct entry": fix a mistake in a step that was already saved.

    GET  /api/procurements/<ref>/corrections    the saved entries this user may correct, with their values
    POST /api/procurements/<ref>/corrections    {reason, changes: {key: {from, to}}}

Who     Secretariat: notice, bid amounts, Notice of Award, contract / Purchase Order, Notice to Proceed, delivery dates.
        BAC Member: resolution number and date.
Rules   * A reason is required. The old value, the new value and the reason go to the activity log, which is never edited.
        * Only values can be corrected. The status, the bidders and the chosen winner stay as they are.
        * "from" must still be the saved value; otherwise someone else changed it first and nothing is saved.
        * The same limits as when the entry was first saved: no bid above the ABC, dates in order, numbers not reused.
          Date order is checked only for the dates being changed, so an old record can be corrected step by step.
        * A corrected bid amount re-ranks the bids; if that bid won, the awarded amount follows it.
"""

from datetime import date
from decimal import Decimal

from flask import Blueprint, current_app, g, jsonify

from auth import require_role
from clock import today_local
from db import get_db_connection
from document_checklist import is_missing_table
from procurement_api import (ApiError, REFERENCE_PATTERN, ValidationError, clean_amount, clean_date, clean_text,
                             json_error, lock_procurement, log_activity)
from workflow_api import (AWARDED, IMPL_LABEL, REF_MAX, _bids_of_notice, _day, _latest_notice, _latest_resolution,
                          _payload, _philgeps_ref_owner, _respond, _setting, current_resolution, po_serves_as_contract)

corrections_bp = Blueprint("corrections", __name__)

REASON_MIN, REASON_MAX = 10, 500


def _procurement(cur, reference):
    cur.execute("SELECT procurement_id, reference_no, status, abc, data_source FROM procurements "
                "WHERE reference_no = %s AND archived_at IS NULL AND data_source IN ('sample', 'encoded', 'public')",
                (reference,))
    return cur.fetchone()


def _entries(cur, p, role):
    """[{key, group, label, type, value, required, table, column, idcol, id, part}] - `part` is the step for date checks.
    The table and column names are constants of this file; only values ever come from the browser."""
    pid, out = p["procurement_id"], []

    def add(key, group, label, kind, value, table, column, idcol, row_id, part=None, required=True, also=None):
        value = _day(value) if kind == "date" else (f"{Decimal(str(value)):.2f}" if kind == "money" else value)
        out.append({"key": key, "group": group, "label": label, "type": kind, "value": value, "required": required,
                    "table": table, "column": column, "idcol": idcol, "id": row_id, "part": part, "also": also})

    if role == "member":
        res = current_resolution(_latest_resolution(cur, pid), p["status"])
        if res:
            add("resolutionNo", "BAC resolution", "Resolution no.", "text", res["resolution_no"], "bac_resolutions",
                "resolution_no", "resolution_id", res["resolution_id"])
            add("resolutionDate", "BAC resolution", "Resolution date", "date", res["resolution_date"], "bac_resolutions",
                "resolution_date", "resolution_id", res["resolution_id"], "resolution")
        return out
    if role != "secretariat":
        return out

    n = _latest_notice(cur, pid)
    if n:
        nid = n["notice_id"]
        grp = f"Notice ({n['notice_type']})"
        add("philgepsRef", grp, "PhilGEPS reference no.", "text", n["philgeps_ref"], "bid_notices", "philgeps_ref",
            "notice_id", nid, required=_setting(cur, "require_philgeps_ref", "1") == "1")
        add("publishedDate", grp, "Posting date", "date", n["published_date"], "bid_notices", "published_date",
            "notice_id", nid, "published")
        add("deadline", grp, "Submission deadline", "date", n["submission_deadline"], "bid_notices",
            "submission_deadline", "notice_id", nid, "deadline")
    cur.execute("SELECT a.award_id, a.bid_id, a.notice_no, a.award_date, a.published_date, a.awarded_amount, a.lot_no, "
                "a.contract_id, c.contract_no, c.contract_date FROM award_notices a "
                "LEFT JOIN contracts c ON c.contract_id = a.contract_id WHERE a.procurement_id = %s ORDER BY a.award_id",
                (pid,))
    awards = cur.fetchall()
    lots = len(awards) > 1
    in_lots = {a["bid_id"] for a in awards} if lots else set()
    for b in (_bids_of_notice(cur, n["notice_id"]) if n else []):
        if b["bid_id"] not in in_lots:           # the bid of an award by lot is the sum of its lots (corrected below)
            add(f"bid.{b['bid_id']}", "Bid amounts (PHP)", b["supplier_name"], "money", b["bid_amount"], "bids",
                "bid_amount", "bid_id", b["bid_id"])
    if p["status"] != AWARDED:
        return out
    try:
        cur.execute("SELECT impl_id, doc_type, doc_no, doc_date, delivery_date, accepted_date FROM implementation_docs "
                    "WHERE procurement_id = %s", (pid,))
        im = cur.fetchone()
    except Exception as exc:
        if not is_missing_table(exc):
            raise
        im = None
    seen, po_contract = set(), False
    for a in awards:
        tail = f" {a['lot_no']}" if lots and a["lot_no"] is not None else ""
        grp = "Notice of Award" + (f" - lot{tail}" if tail else "")
        aid = a["award_id"]
        add(f"noaNo.{aid}", grp, "NOA no.", "text", a["notice_no"], "award_notices", "notice_no", "award_id", aid)
        add(f"awardDate.{aid}", grp, "Award date", "date", a["award_date"], "award_notices", "award_date", "award_id",
            aid, "award")
        add(f"noaPosted.{aid}", grp, "Posted on PhilGEPS", "date", a["published_date"], "award_notices",
            "published_date", "award_id", aid, "noaPosted", required=False)
        if lots:
            add(f"lotAmount.{aid}", grp, "Awarded amount (PHP)", "money", a["awarded_amount"], "award_notices",
                "awarded_amount", "award_id", aid, also=("lot", a["bid_id"]))
        cid = a["contract_id"]
        if cid is not None and cid not in seen:
            seen.add(cid)
            is_po = im is not None and po_serves_as_contract(im["doc_type"], im["doc_no"], _day(im["doc_date"]),
                                                             a["contract_no"], _day(a["contract_date"]))
            po_contract = po_contract or is_po
            name = "Purchase Order" if is_po else "Contract"
            grp = name + (" (serves as the contract)" if is_po else "")
            add(f"contractNo.{cid}", grp, f"{name} no.", "text", a["contract_no"], "contracts", "contract_no",
                "contract_id", cid, also=("po", "doc_no", im["impl_id"]) if is_po else None)
            add(f"contractDate.{cid}", grp, f"{name} date", "date", a["contract_date"], "contracts", "contract_date",
                "contract_id", cid, "contract", also=("po", "doc_date", im["impl_id"]) if is_po else None)
    if im is not None:
        iid, name = im["impl_id"], IMPL_LABEL.get(im["doc_type"], "Document")
        if not po_contract:
            add("docNo", name, f"{name} no.", "text", im["doc_no"], "implementation_docs", "doc_no", "impl_id", iid)
            add("docDate", name, f"{name} date", "date", im["doc_date"], "implementation_docs", "doc_date", "impl_id",
                iid, "order")
        if im["delivery_date"] is not None:
            add("deliveryDate", "Delivery and acceptance", "Delivery / completion date", "date", im["delivery_date"],
                "implementation_docs", "delivery_date", "impl_id", iid, "delivery")
        if im["accepted_date"] is not None:
            add("acceptedDate", "Delivery and acceptance", "Inspection and acceptance date", "date",
                im["accepted_date"], "implementation_docs", "accepted_date", "impl_id", iid, "accepted")
    try:
        cur.execute("SELECT ntp_no, ntp_date FROM goods_notices_to_proceed WHERE procurement_id = %s", (pid,))
        ntp = cur.fetchone()
    except Exception as exc:
        if not is_missing_table(exc):
            raise
        ntp = None
    if ntp:
        add("ntpNo", "Notice to Proceed", "Notice to Proceed no.", "text", ntp["ntp_no"], "goods_notices_to_proceed",
            "ntp_no", "procurement_id", pid)
        add("ntpDate", "Notice to Proceed", "Notice to Proceed date", "date", ntp["ntp_date"],
            "goods_notices_to_proceed", "ntp_date", "procurement_id", pid, "ntp")
    return out


# (earlier step, later step, may they fall on the same day)
DATE_ORDER = (("published", "deadline", True), ("deadline", "award", False), ("resolution", "award", True),
              ("award", "noaPosted", True), ("award", "contract", True), ("contract", "order", True),
              ("contract", "ntp", True), ("order", "delivery", True), ("contract", "delivery", True),
              ("delivery", "accepted", True))
PART_NAMES = {"published": "posting date", "deadline": "submission deadline", "resolution": "BAC resolution date",
              "award": "award date", "noaPosted": "PhilGEPS posting date of the award", "contract": "contract date",
              "order": "Purchase Order / Notice to Proceed date", "ntp": "Notice to Proceed date",
              "delivery": "delivery / completion date", "accepted": "acceptance date"}


def _other_dates(cur, p, entries):
    """{step: [dates]} of the steps this role cannot edit but whose dates must stay in order."""
    have = {e["part"] for e in entries}
    out = {}
    if "resolution" not in have:
        res = current_resolution(_latest_resolution(cur, p["procurement_id"]), p["status"])
        if res and res["resolution_date"]:
            out["resolution"] = [_day(res["resolution_date"])]
    if "award" not in have:
        cur.execute("SELECT award_date FROM award_notices WHERE procurement_id = %s AND award_date IS NOT NULL",
                    (p["procurement_id"],))
        out["award"] = [_day(r["award_date"]) for r in cur.fetchall()]
    return out


def _check_dates(entries, new, others, errors):
    changed = {e["part"] for e in entries if e["type"] == "date" and e["key"] in new}
    dates = dict(others)
    for e in entries:
        value = new.get(e["key"], e["value"])
        if e["part"] and value:
            dates.setdefault(e["part"], []).append(value)
    for a, b, same_day in DATE_ORDER:
        if not {a, b} & changed or not dates.get(a) or not dates.get(b):
            continue
        last, first = max(dates[a]), min(dates[b])
        if last > first or (last == first and not same_day):
            key = next(e["key"] for e in entries if e["key"] in new and e["part"] in (a, b))
            errors[key] = (f"The {PART_NAMES[b]} ({first}) must be " + ("on or " if same_day else "")
                           + f"after the {PART_NAMES[a]} ({last}).")


def _clean(cur, p, entries, changes, errors):
    """{key: new value as text} of the entries that really change."""
    by_key = {e["key"]: e for e in entries}
    new = {}
    for key, change in changes.items():
        e = by_key.get(key)
        if e is None or not isinstance(change, dict):
            raise ApiError("One of the entries is no longer available for correction. Open the window again. "
                           "Nothing was saved.", 409, code="stale")
        if (change.get("from") or None) != (e["value"] or None):
            raise ApiError(f"{e['label']} was changed by someone else after you opened this window. Open it again to see "
                           "the current value. Nothing was saved.", 409, code="stale")
        label, item = e["label"], {key: change.get("to")}
        if e["type"] == "money":
            amount = clean_amount(item, key, errors, label=f"Amount of {label}" if key.startswith("bid.") else label)
            if amount is not None and amount > Decimal(str(p["abc"])):
                errors[key] = f"{amount:,.2f} is above the ABC ({Decimal(str(p['abc'])):,.2f})."
            value = None if amount is None else f"{amount:.2f}"
        elif e["type"] == "date":
            day = clean_date(item, key, errors, label=label, required=e["required"])
            if day and e["part"] != "deadline" and day > today_local():
                errors[key] = f"{label} cannot be in the future."
            value = day.isoformat() if day else None
        else:
            value = clean_text(item, key, errors, label=label, max_len=REF_MAX, required=e["required"])
        if key not in errors and value != (e["value"] or None):
            new[key] = value
    for key, value in new.items():                       # numbers that must stay unique
        e = by_key[key]
        if e["type"] != "text" or value is None:
            continue
        if key == "philgepsRef":
            other = _philgeps_ref_owner(cur, value)
            if other is not None and other["procurement_id"] != p["procurement_id"]:
                errors[key] = f"PhilGEPS reference {value} is already recorded on {other['reference_no']}."
            continue
        cur.execute(f"SELECT COUNT(*) AS n FROM {e['table']} WHERE {e['column']} = %s AND {e['idcol']} <> %s",
                    (value, e["id"]))
        if int(cur.fetchone()["n"]):
            errors[key] = f"{e['label']} {value} is already used by another record."
    return new


def _rerank(cur, procurement_id):
    """Rank the bids of the latest notice again (lowest = 1). Returns the bids in their new order."""
    bids = _bids_of_notice(cur, _latest_notice(cur, procurement_id)["notice_id"])
    order = sorted(bids, key=lambda b: (Decimal(str(b["bid_amount"])), b["rank_no"] or 9999, b["bid_id"]))
    for rank, b in enumerate(order, start=1):
        if b["rank_no"] != rank:
            cur.execute("UPDATE bids SET rank_no = %s WHERE bid_id = %s", (rank, b["bid_id"]))
    return order


@corrections_bp.route("/api/procurements/<reference>/corrections", methods=["GET"])
@require_role("secretariat", "member")
def list_corrections(reference):
    if not REFERENCE_PATTERN.match(reference or ""):
        return json_error("Procurement not found.", 404)
    conn = get_db_connection()
    try:
        cur = conn.cursor(dictionary=True, buffered=True)
        p = _procurement(cur, reference)
        if p is None:
            return json_error("Procurement not found.", 404)
        entries = _entries(cur, p, g.user["role"])
    except Exception:
        current_app.logger.exception("Could not load the entries of %s", reference)
        return json_error("Could not load the saved entries.", 500)
    finally:
        conn.close()
    response = jsonify({"status": "success", "id": p["reference_no"], "entries": [
        {k: e[k] for k in ("key", "group", "label", "type", "value", "required")} for e in entries]})
    response.headers["Cache-Control"] = "no-store"
    return response


@corrections_bp.route("/api/procurements/<reference>/corrections", methods=["POST"])
@require_role("secretariat", "member")
def save_corrections(reference):
    def tx(cur):
        payload = _payload()
        lock_procurement(cur, reference)
        p = _procurement(cur, reference)
        if p is None:
            raise ApiError("This record is archived. Nothing was saved.", 409)
        pid, errors = p["procurement_id"], {}
        reason = clean_text(payload, "reason", errors, label="Reason", max_len=REASON_MAX)
        if reason is not None and len(reason) < REASON_MIN:
            errors["reason"] = f"Write the reason in at least {REASON_MIN} characters."
        changes = payload.get("changes")
        if not isinstance(changes, dict) or not changes:
            raise ValidationError({"changes": "Change at least one entry."})
        entries = _entries(cur, p, g.user["role"])
        new = _clean(cur, p, entries, changes, errors)
        _check_dates(entries, new, _other_dates(cur, p, entries), errors)
        by_key = {e["key"]: e for e in entries}
        lot_bids = {by_key[k]["also"][1] for k in new if k.startswith("lotAmount.")}
        if lot_bids and not errors:
            total = sum(Decimal(new.get(e["key"], e["value"])) for e in entries if e["key"].startswith("lotAmount."))
            if total > Decimal(str(p["abc"])):
                errors[next(k for k in new if k.startswith("lotAmount."))] = (
                    f"The lots together ({total:,.2f}) are above the ABC ({Decimal(str(p['abc'])):,.2f}).")
        if errors:
            raise ValidationError(errors)
        if not new:
            raise ValidationError({"changes": "Change at least one entry."})

        notes = []
        for key, value in new.items():
            e = by_key[key]
            cur.execute(f"UPDATE {e['table']} SET {e['column']} = %s WHERE {e['idcol']} = %s", (value, e["id"]))
            if e["also"] and e["also"][0] == "po":           # the PO is saved as the contract too: keep both the same
                cur.execute(f"UPDATE implementation_docs SET {e['also'][1]} = %s WHERE impl_id = %s",
                            (value, e["also"][2]))
            if key.startswith("bid."):
                cur.execute("UPDATE award_notices SET awarded_amount = %s WHERE bid_id = %s", (value, e["id"]))
            show = (lambda v: "none" if not v else f"{Decimal(v):,.2f}") if e["type"] == "money" else (lambda v: v or "none")
            what = f"Bid of {e['label']}" if key.startswith("bid.") else (
                f"{e['group']}: {e['label']}" if "lot" in e["group"] else e["label"])
            notes.append(f"{what}: {show(e['value'])} -> {show(value)}")
        for bid_id in lot_bids:
            cur.execute("SELECT SUM(awarded_amount) AS total FROM award_notices WHERE bid_id = %s", (bid_id,))
            cur.execute("UPDATE bids SET bid_amount = %s WHERE bid_id = %s", (cur.fetchone()["total"], bid_id))
        warnings = []
        if lot_bids or any(k.startswith("bid.") for k in new):
            order = _rerank(cur, pid)
            cur.execute("SELECT bid_id FROM award_notices WHERE procurement_id = %s ORDER BY award_id DESC LIMIT 1", (pid,))
            row = cur.fetchone()
            res = current_resolution(_latest_resolution(cur, pid), p["status"])
            chosen = row["bid_id"] if row else (res["recommended_bid_id"] if res else None)
            if chosen is not None and order and order[0]["bid_id"] != chosen:
                warnings.append(f"After this correction the lowest bid is {order[0]['supplier_name']}, not the "
                                + ("winning" if row else "recommended") + " bid. Check the BAC resolution.")
        cur.execute("UPDATE procurements SET updated_by = %s, updated_at = NOW() WHERE procurement_id = %s",
                    (g.user["user_id"], pid))
        log_activity(cur, "Entry corrected", f"{p['reference_no']} - " + "; ".join(notes) + f". Reason: {reason}",
                     entity_id=pid, tone="warn")
        return {"message": f"{len(new)} entr{'y' if len(new) == 1 else 'ies'} of {p['reference_no']} corrected. "
                           "The old value and the reason are in the activity log.", "warnings": warnings}
    return _respond(reference, tx, "correction")
