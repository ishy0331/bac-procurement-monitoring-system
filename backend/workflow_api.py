"""
backend/workflow_api.py - Procurement workflow steps saved to MariaDB.

Replaces the browser-only "demo" actions of the registry with real, audited saves:

    GET  /api/procurements/<ref>/workflow    all staff     notice, bids, resolution, award and contract
    POST /api/procurements/<ref>/notice      Secretariat   Pre-Procurement       -> Posted (ITB/RFQ)
                                                 Failed Bidding        -> Posted (ITB/RFQ)   (re-posting)
    POST /api/procurements/<ref>/bids        Secretariat   Posted (ITB/RFQ)      -> Under Evaluation
    POST /api/procurements/<ref>/resolution  BAC Member    Under Evaluation      -> Recommended for Award
                                                                                 or Failed Bidding
    POST /api/procurements/<ref>/award       Secretariat   Recommended for Award -> Awarded
    POST /api/procurements/<ref>/contract    Secretariat   Awarded (no contract yet): record the contract
    POST /api/procurements/<ref>/implementation  Secretariat  Awarded: Notice to Proceed (works, consulting) or
                                                 Purchase Order (goods). For goods the PO may serve as the contract.
    POST /api/procurements/<ref>/goods-ntp   Secretariat   Awarded goods with a contract / PO: Notice to Proceed
    POST /api/procurements/<ref>/philgeps-award  Secretariat  Awarded: date the Notice of Award was posted on PhilGEPS

Rules (the same ones seed.py validates for the sample data):
  * One transaction per step. The procurement row is locked FIRST (SELECT ... FOR UPDATE), the status is
    checked on the locked row, then the rows are written, the status is changed and one activity_log row is
    inserted. Any error rolls everything back; deadlocks / lock timeouts are retried (procurement_api.run_write).
  * The browser never chooses the status, the awardee or the awarded amount.
  * Every bid must be within the ABC. Bids are ranked by amount (lowest = rank 1).
  * The lowest bid is NOT automatically the winner: a BAC Member's resolution picks the recommended bid
    (LCRB/SCRB need a bid from the latest notice and completed post-qualification; FAIL has no bid).
  * The Notice of Award copies the supplier and amount of the recommended bid. One award per procurement.
  * Suppliers are matched by match_key inside the procurement's own data_source (sample or encoded), so City
    records never link to PhilGEPS reference suppliers.
  * After each committed step the knowledge graph is updated (graph_autosync); a failed sync never undoes a save.
"""

import difflib
import re
from datetime import date
from clock import today_local
from decimal import Decimal

from flask import Blueprint, current_app, g, jsonify, request

from auth import require_role
from procurement_api import (ApiError, ValidationError, RETRYABLE_ERRNOS, REFERENCE_PATTERN, clean_amount,
                             clean_date, clean_text, graph_after_write, json_error, lock_procurement,
                             log_activity, normalize_key, run_write)
from db import get_db_connection

workflow_bp = Blueprint("workflow", __name__)

STAFF_ROLES = ("secretariat", "member", "admin")

PRE = "Pre-Procurement"
POSTED = "Posted (ITB/RFQ)"
EVALUATION = "Under Evaluation"
RECOMMENDED = "Recommended for Award"
AWARDED = "Awarded"
FAILED = "Failed Bidding"

NOTICE_TYPES = ("ITB", "RFQ")
RECOMMENDATIONS = ("LCRB", "SCRB", "FAIL")
BASIS_LABELS = {
    "LCRB": "Lowest Calculated Responsive Bid (LCRB)",
    "SCRB": "Single Calculated Responsive Bid (SCRB)",
    "FAIL": "Failure of Bidding",
}
MAX_BIDS = 30
REF_MAX = 50            # PhilGEPS ref, resolution no., NOA no., contract no.
SUPPLIER_MAX = 255


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _num(value):
    return float(value) if isinstance(value, Decimal) else value


def _day(value):
    if value is None:
        return None
    if hasattr(value, "date") and callable(value.date):
        value = value.date()
    return value.isoformat() if isinstance(value, date) else str(value)[:10]


def _setting(cur, key, default=None):
    cur.execute("SELECT setting_value FROM system_settings WHERE setting_key = %s", (key,))
    row = cur.fetchone()
    return str(row["setting_value"]).strip() if row and row["setting_value"] is not None else default


def _require_status(locked, allowed, step):
    if locked["status"] not in allowed:
        raise ApiError(f"{locked['reference_no']} is '{locked['status']}', so {step} is not possible. "
                       "Reload the registry. Nothing was saved.", 409, code="wrong_status",
                       currentStatus=locked["status"])


def _set_status(cur, procurement_id, status):
    cur.execute("UPDATE procurements SET status = %s, updated_by = %s, updated_at = NOW() "
                "WHERE procurement_id = %s", (status, g.user["user_id"], procurement_id))


def _procurement_extra(cur, procurement_id):
    cur.execute("SELECT p.abc, p.mode_id, m.name AS mode_name FROM procurements p "
                "JOIN procurement_modes m ON m.mode_id = p.mode_id WHERE p.procurement_id = %s",
                (procurement_id,))
    return cur.fetchone()


def _latest_notice(cur, procurement_id):
    cur.execute("SELECT notice_id, notice_type, philgeps_ref, published_date, submission_deadline, bids_received "
                "FROM bid_notices WHERE procurement_id = %s ORDER BY notice_id DESC LIMIT 1", (procurement_id,))
    return cur.fetchone()


def _latest_resolution(cur, procurement_id):
    cur.execute("SELECT resolution_id, resolution_no, recommendation, recommended_bid_id, "
                "post_qualification_done, resolution_date FROM bac_resolutions "
                "WHERE procurement_id = %s ORDER BY resolution_id DESC LIMIT 1", (procurement_id,))
    return cur.fetchone()


def current_resolution(resolution, status):
    """The resolution of the CURRENT bidding. After a failed bidding is posted again, the latest resolution on file is
    still the failure of the earlier bidding until the BAC logs a new one; that one is history."""
    if resolution is not None and resolution["recommendation"] == "FAIL" and status != FAILED:
        return None
    return resolution


def _bidding_deadline(cur, procurement_id):
    """ISO date of the submission deadline on the latest bid notice (the day the bidding period closes), or None."""
    notice = _latest_notice(cur, procurement_id)
    return _day(notice["submission_deadline"]) if notice and notice["submission_deadline"] else None


def _premature_message(deadline):
    pretty = date.fromisoformat(deadline).strftime("%b %d, %Y")
    return (f"The bidding period closes on {pretty}. A Notice of Award cannot be issued, or dated, on or before the "
            "submission deadline: bids are opened only after it closes and must still be evaluated, post-qualified "
            "and recommended by the BAC.")


def find_supplier_by_key(cur, data_source, key, exclude_id=None):
    """The existing supplier of this data_source whose name normalises to `key`, or None.

    Older rows can have an empty match_key; matching on match_key alone would miss them and a second record of the
    same business would be created. So rows with an empty key are compared on their normalised name too."""
    cur.execute("SELECT supplier_id, name, match_key FROM suppliers WHERE data_source = %s "
                "AND (match_key = %s OR match_key IS NULL OR match_key = '') ORDER BY supplier_id", (data_source, key))
    for row in cur.fetchall():
        if exclude_id is not None and row["supplier_id"] == exclude_id:
            continue
        if row["match_key"] == key or (not row["match_key"] and normalize_key(row["name"]) == key):
            return row
    return None


def _ensure_supplier(cur, name, data_source):
    """Find the supplier by match_key within the same data_source, or create it."""
    key = normalize_key(name)
    row = find_supplier_by_key(cur, data_source, key)
    if row:
        return row["supplier_id"], row["name"], False
    sql = ("INSERT INTO suppliers (name, match_key, address, city, province, tin, philgeps_reg_no, "
           "data_source, verified_same_as_id) VALUES (%s, %s, %s, %s, %s, NULL, NULL, %s, NULL)")
    try:
        cur.execute(sql, (name, key, None, None, None, data_source))
    except Exception as exc:
        if getattr(exc, "errno", None) != 1048:      # "Column cannot be null": address/city/province required
            raise
        cur.execute(sql, (name, key, "", "", "", data_source))
    return cur.lastrowid, name, True


SIMILAR_SUPPLIER_RATIO = 0.88     # plain spelling: one or two wrong, missing or extra letters
SOUND_SIMILAR_RATIO = 0.85        # same after spelling variants are folded together (see _sound_key)
WORD_MIN_RATIO = 0.84             # every word of the shorter name has a close match in the other name


def _sound_key(key):
    """Fold common spelling variants (Philippine/Filipino, Construction/Konstruksyon, Enterprises/Enterprizes ...)
    so that names which only differ in how they are spelled compare as equal."""
    s = re.sub(r"[^a-z0-9 ]", " ", key.lower())
    s = s.replace("ph", "f").replace("ck", "k").replace("qu", "kw").replace("x", "ks")
    s = re.sub(r"c(?=[aou])", "k", s)
    s = re.sub(r"c", "s", s)
    s = s.replace("z", "s").replace("y", "i").replace("j", "h").replace("v", "b")
    s = re.sub(r"(.)\1+", r"\1", s)                  # double letters
    s = re.sub(r"(?<=\w)[aeiou]+", "", s)            # vowels after the first letter of each word
    return re.sub(r"\s+", " ", s).strip()


def _words_close(a, b):
    """True when each word of the shorter name closely matches some word of the other name (word order and an
    extra word such as 'Trading' do not matter)."""
    wa, wb = a.split(), b.split()
    if len(wa) > len(wb):
        wa, wb = wb, wa
    if not wa:
        return False
    for w in wa:
        if not any(difflib.SequenceMatcher(None, w, x).ratio() >= WORD_MIN_RATIO for x in wb):
            return False
    return True


def _supplier_closeness(key, known_key):
    """Closeness (0-1) of two normalised supplier names; 1.0 means 'treat as a likely typo/variant'."""
    plain = difflib.SequenceMatcher(None, key, known_key).ratio()
    if plain >= SIMILAR_SUPPLIER_RATIO:
        return plain
    sk, sn = _sound_key(key), _sound_key(known_key)
    if sk and sn and difflib.SequenceMatcher(None, sk, sn).ratio() >= SOUND_SIMILAR_RATIO:
        return SIMILAR_SUPPLIER_RATIO
    if len(key.split()) > 1 and len(known_key.split()) > 1 and _words_close(key, known_key):
        return SIMILAR_SUPPLIER_RATIO
    return plain


def _similar_suppliers(cur, names, data_source):
    """[(entered name, existing supplier name)] for names that are close to, but not the same as, a known supplier."""
    cur.execute("SELECT name, match_key FROM suppliers WHERE data_source = %s", (data_source,))
    known = [(r["name"], r["match_key"]) for r in cur.fetchall() if r["match_key"]]
    keys = {k for _, k in known}
    found = []
    for name in names:
        key = normalize_key(name)
        if not key or key in keys:                      # exact (normalised) match: handled as the same supplier
            continue
        best = max(((_supplier_closeness(key, k), n) for n, k in known), default=(0, None))
        if best[0] >= SIMILAR_SUPPLIER_RATIO:
            found.append((name, best[1]))
    return found


def _duplicate_check(cur, table, column, value, label):
    cur.execute(f"SELECT COUNT(*) AS n FROM {table} WHERE {column} = %s", (value,))
    if int(cur.fetchone()["n"]):
        raise ValidationError({column: f"{label} {value} is already used by another record."})


def _philgeps_ref_owner(cur, ref):
    """The procurement (id, reference_no) whose bid notice already carries this PhilGEPS reference, or None.
    Compared without spaces and letter case, among City records (sample/encoded), not the PhilGEPS abstracts."""
    key = re.sub(r"\s+", "", ref).upper()
    cur.execute("SELECT n.procurement_id, n.philgeps_ref, p.reference_no FROM bid_notices n "
                "JOIN procurements p ON p.procurement_id = n.procurement_id "
                "WHERE n.philgeps_ref IS NOT NULL AND p.data_source IN ('sample', 'encoded', 'public')")
    for row in cur.fetchall():
        if re.sub(r"\s+", "", str(row["philgeps_ref"])).upper() == key:
            return row
    return None


def _bids_of_notice(cur, notice_id):
    cur.execute("SELECT b.bid_id, b.bid_amount, b.rank_no, b.supplier_id, s.name AS supplier_name "
                "FROM bids b JOIN suppliers s ON s.supplier_id = b.supplier_id WHERE b.notice_id = %s "
                "ORDER BY b.rank_no IS NULL, b.rank_no, b.bid_amount, b.bid_id", (notice_id,))
    return cur.fetchall()


def _respond(reference, transaction, step_label, ok_status=200):
    """Common reply handling for the write endpoints."""
    if not REFERENCE_PATTERN.match(reference or ""):
        return json_error("Procurement not found.", 404)
    try:
        result = run_write(transaction)
    except ValidationError as exc:
        return json_error("Please correct the highlighted fields. Nothing was saved.", 400, errors=exc.errors)
    except ApiError as exc:
        return json_error(exc.message, exc.status, **exc.extra)
    except Exception as exc:
        current_app.logger.exception("Workflow step '%s' failed for %s", step_label, reference)
        errno = getattr(exc, "errno", None)
        if errno in RETRYABLE_ERRNOS:
            return json_error("The system is busy. Please try again. Nothing was saved.", 503)
        if errno == 1062:
            return json_error("One of the numbers you entered is already used by another record. "
                              "Nothing was saved.", 409, code="duplicate")
        return json_error(f"Could not save the {step_label}. Nothing was saved.", 500)
    graph = graph_after_write(f"{step_label} for {reference}")
    body = {"status": "success", "message": result.pop("message"), "graph": graph,
            "warnings": result.pop("warnings", [])}
    body.update(result)
    return jsonify(body), ok_status


def _payload():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        raise ValidationError({"body": "Request body must be JSON."})
    return payload


# ---------------------------------------------------------------------------
# Read: the full workflow of one procurement
# ---------------------------------------------------------------------------
def fetch_workflow(cur, reference):
    cur.execute("SELECT p.procurement_id, p.reference_no, p.title, p.status, p.abc, p.data_source, "
                "p.procurement_class, m.name AS mode_name FROM procurements p JOIN procurement_modes m ON m.mode_id = p.mode_id "
                "WHERE p.reference_no = %s AND p.data_source IN ('sample', 'encoded', 'public') AND p.archived_at IS NULL",
                (reference,))
    p = cur.fetchone()
    if p is None:
        return None
    pid = p["procurement_id"]
    notice = _latest_notice(cur, pid)
    bids = _bids_of_notice(cur, notice["notice_id"]) if notice else []
    resolution = current_resolution(_latest_resolution(cur, pid), p["status"])
    cur.execute("SELECT a.award_id, a.lot_no, a.notice_no, a.award_date, a.published_date, a.awarded_amount, a.award_basis, a.bid_id, "
                "a.contract_id, s.name AS supplier_name, c.contract_no, c.contract_date "
                "FROM award_notices a JOIN suppliers s ON s.supplier_id = a.supplier_id "
                "LEFT JOIN contracts c ON c.contract_id = a.contract_id "
                "WHERE a.procurement_id = %s ORDER BY a.award_id DESC", (pid,))
    awards = cur.fetchall()
    award = awards[0] if awards else None
    cur.execute("SELECT notice_id, notice_type, philgeps_ref, published_date, submission_deadline, bids_received "
                "FROM bid_notices WHERE procurement_id = %s ORDER BY notice_id", (pid,))
    notices = cur.fetchall()
    notice_count = len(notices)
    cur.execute("SELECT resolution_no, resolution_date FROM bac_resolutions WHERE procurement_id = %s "
                "AND recommendation = 'FAIL' ORDER BY resolution_id", (pid,))
    failures = cur.fetchall()
    if p["status"] == FAILED and failures:
        failures = failures[:-1]                 # the last one is the current result, not an earlier bidding
    impl = _implementation(cur, pid)
    return {
        "procurement": {"id": p["reference_no"], "title": p["title"], "status": p["status"],
                        "abc": _num(p["abc"]), "mode": p["mode_name"], "dataSource": p["data_source"],
                        "defaultNoticeType": "ITB" if p["mode_name"] == "Public Bidding" else "RFQ",
                        "category": p["procurement_class"],
                        "implementationType": IMPL_DOC_TYPE.get(p["procurement_class"])},
        "implementation": impl,
        "goodsNtp": goods_ntp(cur, pid),
        "earlierBiddings": {
            "notices": [{"noticeType": n["notice_type"], "philgepsRef": n["philgeps_ref"],
                         "publishedDate": _day(n["published_date"]), "deadline": _day(n["submission_deadline"]),
                         "bidsReceived": n["bids_received"]} for n in notices[:-1]],
            "failures": [{"resolutionNo": f["resolution_no"], "date": _day(f["resolution_date"])} for f in failures]},
        "notice": ({"noticeType": notice["notice_type"], "philgepsRef": notice["philgeps_ref"],
                    "publishedDate": _day(notice["published_date"]),
                    "deadline": _day(notice["submission_deadline"]), "bidsReceived": notice["bids_received"],
                    "biddingClosed": bool(notice["submission_deadline"])
                                     and _day(notice["submission_deadline"]) < today_local().isoformat(),
                    "count": notice_count} if notice else None),
        "bids": [{"bidId": b["bid_id"], "supplier": b["supplier_name"], "amount": _num(b["bid_amount"]),
                  "rank": b["rank_no"]} for b in bids],
        "resolution": ({"resolutionNo": resolution["resolution_no"],
                        "recommendation": resolution["recommendation"],
                        "basis": BASIS_LABELS.get(resolution["recommendation"]),
                        "recommendedBidId": resolution["recommended_bid_id"],
                        "postQualificationDone": bool(resolution["post_qualification_done"]),
                        "date": _day(resolution["resolution_date"])} if resolution else None),
        "award": ({"noaNo": award["notice_no"], "awardDate": _day(award["award_date"]),
                   "amount": sum(_num(a["awarded_amount"]) or 0 for a in awards),       # all lots together
                   "lots": ([{"lotNo": a["lot_no"], "noaNo": a["notice_no"], "supplier": a["supplier_name"],
                              "amount": _num(a["awarded_amount"])} for a in reversed(awards)] if len(awards) > 1 else []),
                   "basis": award["award_basis"],
                   "supplier": award["supplier_name"], "contractNo": award["contract_no"],
                   "contractDate": _day(award["contract_date"]),
                   "philgepsPostedDate": _day(award["published_date"])} if award else None),
        "requirePhilgepsRef": _setting(cur, "require_philgeps_ref", "1") == "1",
    }


@workflow_bp.route("/api/procurements/<reference>/workflow", methods=["GET"])
@require_role(*STAFF_ROLES)
def get_workflow(reference):
    if not REFERENCE_PATTERN.match(reference or ""):
        return json_error("Procurement not found.", 404)
    conn = None
    try:
        conn = get_db_connection()
        cur = conn.cursor(dictionary=True, buffered=True)
        data = fetch_workflow(cur, reference)
        cur.close()
    except Exception:
        current_app.logger.exception("Could not load the workflow of %s", reference)
        return json_error("Could not load the procurement workflow.", 500)
    finally:
        if conn is not None:
            conn.close()
    if data is None:
        return json_error("Procurement not found.", 404)
    response = jsonify({"status": "success", **data})
    response.headers["Cache-Control"] = "no-store"
    return response


# ---------------------------------------------------------------------------
# 1. Post the ITB / RFQ
# ---------------------------------------------------------------------------
@workflow_bp.route("/api/procurements/<reference>/notice", methods=["POST"])
@require_role("secretariat")
def post_notice(reference):
    def tx(cur):
        payload = _payload()
        locked = lock_procurement(cur, reference)
        _require_status(locked, (PRE, FAILED), "posting the ITB/RFQ")
        again = locked["status"] == FAILED
        errors = {}
        notice_type = payload.get("noticeType")
        if notice_type not in NOTICE_TYPES:
            errors["noticeType"] = "Select ITB or RFQ."
        ref = clean_text(payload, "philgepsRef", errors, label="PhilGEPS reference no.", max_len=REF_MAX,
                         required=False)
        published = clean_date(payload, "publishedDate", errors, label="Posting date", required=False) or today_local()
        deadline = clean_date(payload, "deadline", errors, label="Submission deadline")
        if deadline and deadline < published:
            errors["deadline"] = "The submission deadline cannot be before the posting date."
        if again:                                # a new notice for the same project, after the failed bidding
            earlier = _latest_notice(cur, locked["procurement_id"])
            closed = _day(earlier["submission_deadline"]) if earlier else None
            failure = _latest_resolution(cur, locked["procurement_id"])
            failed_on = _day(failure["resolution_date"]) if failure else None
            if closed and published.isoformat() <= closed:
                errors["publishedDate"] = f"The new posting date must be after the earlier bidding closed ({closed})."
            elif failed_on and published.isoformat() < failed_on:
                errors["publishedDate"] = f"The new posting date cannot be before the failure of bidding was declared ({failed_on})."
        if not ref and _setting(cur, "require_philgeps_ref", "1") == "1":
            errors["philgepsRef"] = "A PhilGEPS reference number is required (system setting)."
        if ref and "philgepsRef" not in errors:
            other = _philgeps_ref_owner(cur, ref)
            if other is not None:
                where = ("this procurement's earlier notice" if other["procurement_id"] == locked["procurement_id"]
                         else other["reference_no"])
                errors["philgepsRef"] = (f"PhilGEPS reference {ref} is already recorded on {where}. PhilGEPS gives every "
                                         "posting its own reference number: check that this notice was not posted twice.")
        if errors:
            raise ValidationError(errors)
        cur.execute("INSERT INTO bid_notices (procurement_id, notice_type, philgeps_ref, published_date, "
                    "submission_deadline, bids_received, posted_by) VALUES (%s, %s, %s, %s, %s, NULL, %s)",
                    (locked["procurement_id"], notice_type, ref, published, deadline, g.user["user_id"]))
        _set_status(cur, locked["procurement_id"], POSTED)
        log_activity(cur, f"{notice_type} {'re-posted' if again else 'posted'}",
                     f"{locked['reference_no']} {'posted again after the failed bidding' if again else 'posted'} ({notice_type}, PhilGEPS ref {ref or 'none'}); "
                     f"submissions until {deadline.isoformat()}.", entity_id=locked["procurement_id"])
        return {"message": f"{locked['reference_no']} is now posted{' again' if again else ''} (open for bidding until "
                           f"{deadline.strftime('%b %d, %Y')})."}
    return _respond(reference, tx, "ITB/RFQ posting")


# ---------------------------------------------------------------------------
# 2. Record the bids received
# ---------------------------------------------------------------------------
@workflow_bp.route("/api/procurements/<reference>/bids", methods=["POST"])
@require_role("secretariat")
def record_bids(reference):
    def tx(cur):
        payload = _payload()
        locked = lock_procurement(cur, reference)
        _require_status(locked, (POSTED,), "recording bids")
        extra = _procurement_extra(cur, locked["procurement_id"])
        abc = Decimal(str(extra["abc"]))
        raw = payload.get("bids")
        if not isinstance(raw, list) or not raw:
            raise ValidationError({"bids": "Enter at least one bid."})
        if len(raw) > MAX_BIDS:
            raise ValidationError({"bids": f"At most {MAX_BIDS} bids can be recorded at once."})
        errors, cleaned, seen = {}, [], set()
        for i, item in enumerate(raw):
            item = item if isinstance(item, dict) else {}
            e = {}
            name = clean_text(item, "supplier", e, label=f"Bidder {i + 1}", max_len=SUPPLIER_MAX)
            amount = clean_amount(item, "amount", e, label=f"Bid {i + 1} amount")
            if amount is not None and amount > abc:
                e["amount"] = f"Bid {i + 1} ({amount:,.2f}) exceeds the ABC ({abc:,.2f}) and cannot be accepted."
            if name:
                key = normalize_key(name)
                if key in seen:
                    e["supplier"] = f"Bidder {i + 1} is listed twice."
                seen.add(key)
            for field, msg in e.items():
                errors[f"bids.{i}.{field}"] = msg
            cleaned.append((name, amount))
        if errors:
            raise ValidationError(errors)
        notice = _latest_notice(cur, locked["procurement_id"])
        if notice is None:
            raise ApiError("No posted notice was found for this procurement. Nothing was saved.", 409)
        warnings = []
        if notice["submission_deadline"] and _day(notice["submission_deadline"]) > today_local().isoformat():
            warnings.append("Bids were recorded before the submission deadline "
                            f"({_day(notice['submission_deadline'])}). Check that this is intended.")
        # A bidder name that is NOT an exact match of a known supplier but is very close to one (a missing or
        # wrong letter) is probably a typo that would create a second supplier. Ask the user to confirm first.
        if payload.get("confirmSimilarSuppliers") is not True:
            similar = _similar_suppliers(cur, [c[0] for c in cleaned], locked["data_source"])
            if similar:
                pairs = "; ".join(f'"{a}" looks like the existing supplier "{b}"' for a, b in similar)
                raise ApiError(f"Check the bidder names: {pairs}. Nothing was saved.", 409,
                               code="similar_supplier", similar=[{"entered": a, "existing": b} for a, b in similar])
        order = sorted(range(len(cleaned)), key=lambda i: (cleaned[i][1], i))     # lowest amount = rank 1
        new_suppliers = []
        for rank, i in enumerate(order, start=1):
            name, amount = cleaned[i]
            supplier_id, stored_name, created = _ensure_supplier(cur, name, locked["data_source"])
            if created:
                new_suppliers.append(stored_name)
            cur.execute("INSERT INTO bids (procurement_id, notice_id, supplier_id, bid_amount, rank_no, recorded_by) "
                        "VALUES (%s, %s, %s, %s, %s, %s)",
                        (locked["procurement_id"], notice["notice_id"], supplier_id, amount, rank,
                         g.user["user_id"]))
        cur.execute("UPDATE bid_notices SET bids_received = %s WHERE notice_id = %s",
                    (len(cleaned), notice["notice_id"]))
        _set_status(cur, locked["procurement_id"], EVALUATION)
        lowest = cleaned[order[0]]
        log_activity(cur, "Bids recorded",
                     f"{locked['reference_no']}: {len(cleaned)} bid(s) recorded; lowest {lowest[0]} at "
                     f"{lowest[1]:,.2f}. Forwarded to the BAC for evaluation."
                     + (f" New supplier record(s): {', '.join(new_suppliers)}." if new_suppliers else ""),
                     entity_id=locked["procurement_id"])
        return {"message": f"{len(cleaned)} bid(s) saved for {locked['reference_no']} and forwarded to the BAC.",
                "warnings": warnings, "newSuppliers": new_suppliers}
    return _respond(reference, tx, "bid record")


# ---------------------------------------------------------------------------
# 3. BAC resolution (BAC Member)
# ---------------------------------------------------------------------------
@workflow_bp.route("/api/procurements/<reference>/resolution", methods=["POST"])
@require_role("member")
def log_resolution(reference):
    def tx(cur):
        payload = _payload()
        locked = lock_procurement(cur, reference)
        _require_status(locked, (EVALUATION,), "logging a BAC resolution")
        errors = {}
        res_no = clean_text(payload, "resolutionNo", errors, label="Resolution no.", max_len=REF_MAX)
        recommendation = payload.get("recommendation")
        if recommendation not in RECOMMENDATIONS:
            errors["recommendation"] = "Select LCRB, SCRB or Failure of Bidding."
        res_date = clean_date(payload, "resolutionDate", errors, label="Resolution date", required=False) or today_local()
        if res_date > today_local():
            errors["resolutionDate"] = "The resolution date cannot be in the future."
        post_qual = payload.get("postQualificationDone") is True
        notice = _latest_notice(cur, locked["procurement_id"])
        bids = _bids_of_notice(cur, notice["notice_id"]) if notice else []
        bid = None
        if recommendation in ("LCRB", "SCRB"):
            if not post_qual:
                errors["postQualificationDone"] = "Post-qualification must be completed before recommending an award."
            wanted = payload.get("recommendedBidId")
            bid = next((b for b in bids if b["bid_id"] == wanted), None) if isinstance(wanted, int) else None
            if bid is None:
                errors["recommendedBidId"] = "Select the recommended bid from the bids of the latest notice."
        if errors:
            raise ValidationError(errors)
        if res_no:
            _duplicate_check(cur, "bac_resolutions", "resolution_no", res_no, "Resolution no.")
        cur.execute("INSERT INTO bac_resolutions (procurement_id, resolution_no, recommendation, recommended_bid_id, "
                    "post_qualification_done, resolution_date, logged_by) VALUES (%s, %s, %s, %s, %s, %s, %s)",
                    (locked["procurement_id"], res_no, recommendation, bid["bid_id"] if bid else None,
                     1 if post_qual else 0, res_date, g.user["user_id"]))
        warnings = []
        if recommendation == "FAIL":
            _set_status(cur, locked["procurement_id"], FAILED)
            log_activity(cur, "Failure of bidding declared",
                         f"{locked['reference_no']} - {res_no}: failure of bidding.", entity_id=locked["procurement_id"],
                         tone="warn")
            message = f"{res_no} saved: failure of bidding declared for {locked['reference_no']}."
        else:
            _set_status(cur, locked["procurement_id"], RECOMMENDED)
            if bid["rank_no"] != 1 and recommendation == "LCRB":
                warnings.append("The recommended bid is not the lowest (rank 1). The resolution should state why "
                                "the lower bids were not responsive.")
            log_activity(cur, "BAC resolution logged",
                         f"{locked['reference_no']} - {res_no} recommends award to {bid['supplier_name']} "
                         f"({bid['bid_amount']:,.2f}, {recommendation}).", entity_id=locked["procurement_id"], tone="ok")
            message = f"{res_no} saved. {locked['reference_no']} is forwarded to the Secretariat for the Notice of Award."
        return {"message": message, "warnings": warnings}
    return _respond(reference, tx, "BAC resolution")


# ---------------------------------------------------------------------------
# 4. Notice of Award (+ optional contract)
# ---------------------------------------------------------------------------
def _clean_contract(payload, errors, required):
    contract_no = clean_text(payload, "contractNo", errors, label="Contract no.", max_len=REF_MAX, required=required)
    contract_date = clean_date(payload, "contractDate", errors, label="Contract date", required=required)
    if bool(contract_no) != bool(contract_date) and "contractNo" not in errors and "contractDate" not in errors:
        errors["contractDate" if contract_no else "contractNo"] = "Enter both the contract no. and the contract date."
    return contract_no, contract_date


def _insert_contract(cur, contract_no, contract_date):
    _duplicate_check(cur, "contracts", "contract_no", contract_no, "Contract no.")
    cur.execute("INSERT INTO contracts (contract_no, contract_date) VALUES (%s, %s)", (contract_no, contract_date))
    return cur.lastrowid


# ---------------------------------------------------------------------------
# After the contract: Notice to Proceed (works, consulting) or Purchase Order (goods), then delivery / completion
# and inspection & acceptance. The Notice to Proceed starts the contract's implementation period; for goods the
# Purchase Order is the order to the supplier. (Statutory periods are not enforced; section numbers of the
# IRR were not verified.) These are RECORDING steps: the procurement stays "Awarded" (no new status), and the
# dates feed the PMR.
# ---------------------------------------------------------------------------
IMPL_DOC_TYPE = {"Goods": "PO", "Infrastructure": "NTP", "Consulting Services": "NTP"}
IMPL_LABEL = {"PO": "Purchase Order", "NTP": "Notice to Proceed"}


def _implementation(cur, procurement_id):
    try:
        cur.execute("SELECT doc_type, doc_no, doc_date, delivery_date, accepted_date FROM implementation_docs "
                    "WHERE procurement_id = %s", (procurement_id,))
        row = cur.fetchone()
        contract = None
        if row is not None:
            cur.execute("SELECT c.contract_no, c.contract_date FROM award_notices a JOIN contracts c "
                        "ON c.contract_id = a.contract_id WHERE a.procurement_id = %s ORDER BY a.award_id DESC LIMIT 1",
                        (procurement_id,))
            contract = cur.fetchone()
    except Exception as exc:
        if getattr(exc, "errno", None) == 1146:         # migrate_round5.py not run yet
            return None
        raise
    if row is None:
        return None
    return {"type": row["doc_type"], "label": IMPL_LABEL.get(row["doc_type"], row["doc_type"]),
            "docNo": row["doc_no"], "docDate": _day(row["doc_date"]), "deliveryDate": _day(row["delivery_date"]),
            "acceptedDate": _day(row["accepted_date"]),
            "servesAsContract": po_serves_as_contract(row["doc_type"], row["doc_no"], _day(row["doc_date"]),
                                                      contract and contract["contract_no"],
                                                      contract and _day(contract["contract_date"]))}


def goods_ntp(cur, procurement_id):
    """Notice to Proceed of a goods project (its Purchase Order is in implementation_docs)."""
    try:
        cur.execute("SELECT ntp_no, ntp_date FROM goods_notices_to_proceed WHERE procurement_id = %s", (procurement_id,))
        row = cur.fetchone()
    except Exception as exc:
        if getattr(exc, "errno", None) == 1146:         # migrate_goods_ntp.py not run yet
            return None
        raise
    return {"docNo": row["ntp_no"], "docDate": _day(row["ntp_date"])} if row else None


def po_serves_as_contract(doc_type, doc_no, doc_date, contract_no, contract_date):
    """For goods the Purchase Order can serve as the contract. Such a PO is saved as the contract too, under the same
    number and date (no separate contract document), so it is recognised by PO no./date == contract no./date."""
    return bool(doc_type == "PO" and contract_no and doc_no == contract_no and doc_date == contract_date)


def _philgeps_posting_problem(posted, award_date):
    if award_date and posted < award_date:
        return f"The PhilGEPS posting date cannot be before the award date ({award_date.isoformat()})."
    if posted > today_local():
        return "The PhilGEPS posting date cannot be in the future."
    return None


@workflow_bp.route("/api/procurements/<reference>/implementation", methods=["POST"])
@require_role("secretariat")
def issue_implementation_doc(reference):
    """Record the Notice to Proceed (works, consulting) or the Purchase Order (goods)."""
    def tx(cur):
        payload = _payload()
        locked = lock_procurement(cur, reference)
        _require_status(locked, (AWARDED,), "recording the Notice to Proceed / Purchase Order")
        cur.execute("SELECT procurement_class FROM procurements WHERE procurement_id = %s", (locked["procurement_id"],))
        doc_type = IMPL_DOC_TYPE.get(cur.fetchone()["procurement_class"])
        if doc_type is None:
            raise ApiError("This procurement has no category, so the document type is unknown. Nothing was saved.", 409)
        label = IMPL_LABEL[doc_type]
        as_contract = payload.get("poServesAsContract") is True
        if as_contract and doc_type != "PO":
            raise ApiError("Only a Purchase Order (goods) can serve as the contract. Record the contract first. "
                           "Nothing was saved.", 409, code="not_goods")
        errors = {}
        doc_no = clean_text(payload, "docNo", errors, label=f"{label} no.", max_len=REF_MAX)
        doc_date = clean_date(payload, "docDate", errors, label=f"{label} date")
        cur.execute("SELECT a.award_id, a.award_date, a.contract_id, c.contract_no, c.contract_date FROM award_notices a "
                    "LEFT JOIN contracts c ON c.contract_id = a.contract_id WHERE a.procurement_id = %s "
                    "ORDER BY a.award_id DESC LIMIT 1", (locked["procurement_id"],))
        award = cur.fetchone()
        if award is None:
            raise ApiError("No Notice of Award was found. Nothing was saved.", 409)
        if as_contract and award["contract_id"] is not None:
            raise ApiError(f"A contract ({award['contract_no']}) is already recorded, so the Purchase Order cannot "
                           "also serve as the contract. Untick that option. Nothing was saved.", 409,
                           code="contract_exists")
        if not as_contract and award["contract_no"] is None:
            hint = (' For goods you can tick "This Purchase Order serves as the contract" instead.'
                    if doc_type == "PO" else "")
            raise ApiError(f"Record the contract first: the {label} follows the contract.{hint} Nothing was saved.",
                           409, code="no_contract")
        if _implementation(cur, locked["procurement_id"]) is not None:
            raise ApiError(f"This procurement already has a {label}. Nothing was saved.", 409, code="exists")
        if doc_date and award["contract_date"] and doc_date.isoformat() < _day(award["contract_date"]):
            errors["docDate"] = f"The {label} date cannot be before the contract date ({_day(award['contract_date'])})."
        if doc_date and as_contract and award["award_date"] and doc_date.isoformat() < _day(award["award_date"]):
            errors["docDate"] = f"The {label} date cannot be before the award date ({_day(award['award_date'])})."
        if doc_date and doc_date > today_local():
            errors["docDate"] = f"The {label} date cannot be in the future."
        if errors:
            raise ValidationError(errors)
        _duplicate_check(cur, "implementation_docs", "doc_no", doc_no, f"{label} no.")
        if as_contract:
            # The PO is also the contract: saved as the contract under the same number and date, so the PMR, the
            # registry and the knowledge graph see a contract exactly as before.
            contract_id = _insert_contract(cur, doc_no, doc_date)
            cur.execute("UPDATE award_notices SET contract_id = %s WHERE award_id = %s", (contract_id, award["award_id"]))
        cur.execute("INSERT INTO implementation_docs (procurement_id, doc_type, doc_no, doc_date, issued_by) "
                    "VALUES (%s, %s, %s, %s, %s)", (locked["procurement_id"], doc_type, doc_no, doc_date,
                                                    g.user["user_id"]))
        cur.execute("UPDATE procurements SET updated_by = %s, updated_at = NOW() WHERE procurement_id = %s",
                    (g.user["user_id"], locked["procurement_id"]))
        note = " (serves as the contract)" if as_contract else ""
        log_activity(cur, f"{label} recorded",
                     f"{locked['reference_no']} - {label} {doc_no} dated {doc_date.isoformat()}{note}.",
                     entity_id=locked["procurement_id"], tone="ok")
        return {"message": f"{label} {doc_no} recorded for {locked['reference_no']}{note}."}
    return _respond(reference, tx, "Notice to Proceed / Purchase Order")


@workflow_bp.route("/api/procurements/<reference>/goods-ntp", methods=["POST"])
@require_role("secretariat")
def record_goods_ntp(reference):
    """Record the Notice to Proceed of a goods project, after its contract (or the PO that serves as the contract)."""
    def tx(cur):
        payload = _payload()
        locked = lock_procurement(cur, reference)
        _require_status(locked, (AWARDED,), "recording the Notice to Proceed")
        cur.execute("SELECT procurement_class FROM procurements WHERE procurement_id = %s", (locked["procurement_id"],))
        if cur.fetchone()["procurement_class"] != "Goods":
            raise ApiError("For works and consulting services, use Record NTP in the registry. Nothing was saved.", 409)
        cur.execute("SELECT c.contract_date FROM award_notices a JOIN contracts c ON c.contract_id = a.contract_id "
                    "WHERE a.procurement_id = %s ORDER BY a.award_id DESC LIMIT 1", (locked["procurement_id"],))
        contract = cur.fetchone()
        if contract is None:
            raise ApiError("Record the contract or Purchase Order first: the Notice to Proceed follows it. "
                           "Nothing was saved.", 409, code="no_contract")
        errors = {}
        ntp_no = clean_text(payload, "docNo", errors, label="Notice to Proceed no.", max_len=REF_MAX)
        ntp_date = clean_date(payload, "docDate", errors, label="Notice to Proceed date")
        signed = _day(contract["contract_date"])
        if ntp_date and signed and ntp_date.isoformat() < signed:
            errors["docDate"] = f"The Notice to Proceed cannot be before the contract / Purchase Order ({signed})."
        if ntp_date and ntp_date > today_local():
            errors["docDate"] = "The Notice to Proceed date cannot be in the future."
        if errors:
            raise ValidationError(errors)
        try:
            cur.execute("SELECT procurement_id FROM goods_notices_to_proceed WHERE procurement_id = %s OR ntp_no = %s",
                        (locked["procurement_id"], ntp_no))
        except Exception as exc:
            if getattr(exc, "errno", None) == 1146:
                raise ApiError("The Notice to Proceed for goods is not installed yet. Ask the administrator to run "
                               "python backend/migrate_goods_ntp.py once. Nothing was saved.", 503) from exc
            raise
        rows = cur.fetchall()
        if any(r["procurement_id"] == locked["procurement_id"] for r in rows):
            raise ApiError("This procurement already has a Notice to Proceed. Nothing was saved.", 409, code="exists")
        if rows:
            raise ValidationError({"docNo": f"Notice to Proceed no. {ntp_no} is already used by another record."})
        cur.execute("INSERT INTO goods_notices_to_proceed (procurement_id, ntp_no, ntp_date, recorded_by) "
                    "VALUES (%s, %s, %s, %s)", (locked["procurement_id"], ntp_no, ntp_date, g.user["user_id"]))
        cur.execute("UPDATE procurements SET updated_by = %s, updated_at = NOW() WHERE procurement_id = %s",
                    (g.user["user_id"], locked["procurement_id"]))
        log_activity(cur, "Notice to Proceed recorded",
                     f"{locked['reference_no']} - Notice to Proceed {ntp_no} dated {ntp_date.isoformat()}.",
                     entity_id=locked["procurement_id"], tone="ok")
        return {"message": f"Notice to Proceed {ntp_no} recorded for {locked['reference_no']}."}
    return _respond(reference, tx, "Notice to Proceed")


@workflow_bp.route("/api/procurements/<reference>/implementation/complete", methods=["POST"])
@require_role("secretariat")
def record_delivery(reference):
    """Record delivery / completion and (optionally) inspection & acceptance."""
    def tx(cur):
        payload = _payload()
        locked = lock_procurement(cur, reference)
        _require_status(locked, (AWARDED,), "recording delivery or completion")
        cur.execute("SELECT impl_id, doc_type, doc_date, accepted_date FROM implementation_docs "
                    "WHERE procurement_id = %s FOR UPDATE", (locked["procurement_id"],))
        doc = cur.fetchone()
        if doc is None:
            raise ApiError("Record the Notice to Proceed / Purchase Order first. Nothing was saved.", 409, code="no_doc")
        if doc["accepted_date"] is not None:
            raise ApiError("Inspection and acceptance is already recorded. Nothing was saved.", 409, code="closed")
        errors = {}
        delivery = clean_date(payload, "deliveryDate", errors, label="Delivery / completion date")
        accepted = clean_date(payload, "acceptedDate", errors, label="Inspection and acceptance date", required=False)
        if delivery and delivery.isoformat() < _day(doc["doc_date"]):
            errors["deliveryDate"] = f"Delivery / completion cannot be before the {IMPL_LABEL[doc['doc_type']]} ({_day(doc['doc_date'])})."
        if delivery and delivery > today_local():
            errors["deliveryDate"] = "The delivery / completion date cannot be in the future."
        if accepted and delivery and accepted < delivery:
            errors["acceptedDate"] = "Acceptance cannot be before delivery / completion."
        if accepted and accepted > today_local():
            errors["acceptedDate"] = "The acceptance date cannot be in the future."
        if errors:
            raise ValidationError(errors)
        cur.execute("UPDATE implementation_docs SET delivery_date = %s, accepted_date = %s WHERE impl_id = %s",
                    (delivery, accepted, doc["impl_id"]))
        cur.execute("UPDATE procurements SET updated_by = %s, updated_at = NOW() WHERE procurement_id = %s",
                    (g.user["user_id"], locked["procurement_id"]))
        log_activity(cur, "Delivery / acceptance recorded",
                     f"{locked['reference_no']} - delivered/completed {delivery.isoformat()}"
                     + (f"; accepted {accepted.isoformat()}" if accepted else "; acceptance pending") + ".",
                     entity_id=locked["procurement_id"], tone="ok")
        return {"message": "Delivery / completion recorded" + (" and accepted." if accepted else ".")}
    return _respond(reference, tx, "delivery / acceptance")


@workflow_bp.route("/api/procurements/<reference>/philgeps-award", methods=["POST"])
@require_role("secretariat")
def record_philgeps_award_posting(reference):
    """Record the date the Notice of Award was posted on PhilGEPS (when it was not entered with the award)."""
    def tx(cur):
        payload = _payload()
        locked = lock_procurement(cur, reference)
        _require_status(locked, (AWARDED,), "recording the PhilGEPS posting of the Notice of Award")
        errors = {}
        posted = clean_date(payload, "philgepsPostedDate", errors, label="Date posted on PhilGEPS")
        cur.execute("SELECT award_id, notice_no, award_date, published_date FROM award_notices WHERE procurement_id = %s "
                    "ORDER BY award_id DESC LIMIT 1", (locked["procurement_id"],))
        award = cur.fetchone()
        if award is None:
            raise ApiError("No Notice of Award was found. Nothing was saved.", 409)
        if award["published_date"] is not None:
            raise ApiError(f"The PhilGEPS posting of {award['notice_no']} is already recorded "
                           f"({_day(award['published_date'])}). Nothing was saved.", 409, code="exists")
        award_day = date.fromisoformat(_day(award["award_date"])) if award["award_date"] else None
        if posted:
            problem = _philgeps_posting_problem(posted, award_day)
            if problem:
                errors["philgepsPostedDate"] = problem
        if errors:
            raise ValidationError(errors)
        cur.execute("UPDATE award_notices SET published_date = %s WHERE award_id = %s", (posted, award["award_id"]))
        cur.execute("UPDATE procurements SET updated_by = %s, updated_at = NOW() WHERE procurement_id = %s",
                    (g.user["user_id"], locked["procurement_id"]))
        log_activity(cur, "NOA posted on PhilGEPS",
                     f"{locked['reference_no']} - {award['notice_no']} posted on PhilGEPS {posted.isoformat()}.",
                     entity_id=locked["procurement_id"], tone="ok")
        return {"message": f"PhilGEPS posting of {award['notice_no']} recorded."}
    return _respond(reference, tx, "PhilGEPS posting")


@workflow_bp.route("/api/procurements/<reference>/award", methods=["POST"])
@require_role("secretariat")
def issue_award(reference):
    def tx(cur):
        payload = _payload()
        locked = lock_procurement(cur, reference)
        _require_status(locked, (RECOMMENDED,), "issuing the Notice of Award")
        errors = {}
        noa_no = clean_text(payload, "noaNo", errors, label="Notice of Award no.", max_len=REF_MAX)
        award_date = clean_date(payload, "awardDate", errors, label="Award date")
        philgeps_posted = clean_date(payload, "philgepsPostedDate", errors, label="Date posted on PhilGEPS",
                                     required=False)
        contract_no, contract_date = _clean_contract(payload, errors, required=False)
        resolution = _latest_resolution(cur, locked["procurement_id"])
        if resolution is None or resolution["recommendation"] not in ("LCRB", "SCRB") \
                or resolution["recommended_bid_id"] is None:
            raise ApiError("There is no BAC resolution recommending an award. Nothing was saved.", 409)
        res_day = _day(resolution["resolution_date"])
        # Bidding period: bids are received until the submission deadline and opened right after it (RA 9184 IRR
        # Sec. 29); evaluation, post-qualification, the BAC resolution and the HoPE's approval follow (Sec. 30-37).
        # So a Notice of Award can never be genuinely issued while the bidding period is still open, nor dated
        # on or before the deadline day.
        deadline = _bidding_deadline(cur, locked["procurement_id"])
        if deadline and today_local().isoformat() <= deadline:
            raise ApiError(_premature_message(deadline) + " Nothing was saved.", 409, code="bidding_open")
        if award_date and res_day and award_date.isoformat() < res_day:
            errors["awardDate"] = f"The award date cannot be before the BAC resolution ({res_day})."
        if award_date and award_date > today_local():
            errors["awardDate"] = "The award date cannot be in the future."
        if award_date and deadline and award_date.isoformat() <= deadline and "awardDate" not in errors:
            errors["awardDate"] = ("Premature award: " + _premature_message(deadline))
        if contract_date and award_date and contract_date < award_date:
            errors["contractDate"] = "The contract date cannot be before the award date."
        if philgeps_posted:
            problem = _philgeps_posting_problem(philgeps_posted, award_date)
            if problem:
                errors["philgepsPostedDate"] = problem
        if errors:
            raise ValidationError(errors)
        cur.execute("SELECT COUNT(*) AS n FROM award_notices WHERE procurement_id = %s", (locked["procurement_id"],))
        if int(cur.fetchone()["n"]):
            raise ApiError("This procurement already has a Notice of Award. Nothing was saved.", 409)
        _duplicate_check(cur, "award_notices", "notice_no", noa_no, "Notice of Award no.")
        cur.execute("SELECT b.bid_id, b.supplier_id, b.bid_amount, s.name AS supplier_name FROM bids b "
                    "JOIN suppliers s ON s.supplier_id = b.supplier_id WHERE b.bid_id = %s",
                    (resolution["recommended_bid_id"],))
        bid = cur.fetchone()
        contract_id = _insert_contract(cur, contract_no, contract_date) if contract_no else None
        cur.execute("INSERT INTO award_notices (procurement_id, supplier_id, contract_id, bid_id, resolution_id, "
                    "notice_no, bid_reference_no, award_date, published_date, awarded_amount, award_basis, "
                    "mode_as_recorded, lot_no, lot_description, lot_quantity, certified_by_person_id, "
                    "certifier_role, issued_by) VALUES (%s, %s, %s, %s, %s, %s, NULL, %s, %s, %s, %s, NULL, NULL, "
                    "NULL, NULL, NULL, NULL, %s)",
                    (locked["procurement_id"], bid["supplier_id"], contract_id, bid["bid_id"],
                     resolution["resolution_id"], noa_no, award_date, philgeps_posted, bid["bid_amount"],
                     BASIS_LABELS[resolution["recommendation"]], g.user["user_id"]))
        _set_status(cur, locked["procurement_id"], AWARDED)
        log_activity(cur, "Notice of Award issued",
                     f"{locked['reference_no']} - {noa_no} to {bid['supplier_name']} ({bid['bid_amount']:,.2f})"
                     + (f"; contract {contract_no} dated {contract_date.isoformat()}" if contract_no else "") + ".",
                     entity_id=locked["procurement_id"], tone="ok")
        return {"message": f"{noa_no} issued to {bid['supplier_name']}. {locked['reference_no']} is now Awarded."}
    return _respond(reference, tx, "Notice of Award")


@workflow_bp.route("/api/procurements/<reference>/contract", methods=["POST"])
@require_role("secretariat")
def record_contract(reference):
    def tx(cur):
        payload = _payload()
        locked = lock_procurement(cur, reference)
        _require_status(locked, (AWARDED,), "recording the contract")
        errors = {}
        contract_no, contract_date = _clean_contract(payload, errors, required=True)
        cur.execute("SELECT award_id, contract_id, award_date FROM award_notices WHERE procurement_id = %s "
                    "ORDER BY award_id DESC LIMIT 1", (locked["procurement_id"],))
        award = cur.fetchone()
        if award is None:
            raise ApiError("No Notice of Award was found. Nothing was saved.", 409)
        if award["contract_id"] is not None:
            raise ApiError("A contract is already recorded for this award. Nothing was saved.", 409)
        if contract_date and award["award_date"] and contract_date.isoformat() < _day(award["award_date"]):
            errors["contractDate"] = f"The contract date cannot be before the award date ({_day(award['award_date'])})."
        if errors:
            raise ValidationError(errors)
        contract_id = _insert_contract(cur, contract_no, contract_date)
        cur.execute("UPDATE award_notices SET contract_id = %s WHERE award_id = %s", (contract_id, award["award_id"]))
        cur.execute("UPDATE procurements SET updated_by = %s, updated_at = NOW() WHERE procurement_id = %s",
                    (g.user["user_id"], locked["procurement_id"]))
        log_activity(cur, "Contract recorded",
                     f"{locked['reference_no']} - contract {contract_no} dated {contract_date.isoformat()}.",
                     entity_id=locked["procurement_id"], tone="ok")
        return {"message": f"Contract {contract_no} recorded for {locked['reference_no']}."}
    return _respond(reference, tx, "contract")
