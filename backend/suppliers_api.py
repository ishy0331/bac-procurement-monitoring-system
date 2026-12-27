"""
backend/suppliers_api.py - Supplier registration.

    GET  /api/suppliers            all staff     registered suppliers (sample + City-encoded) with their representatives
    POST /api/suppliers            Secretariat   register a supplier
    PUT  /api/suppliers/<id>       Secretariat   edit a supplier the City registered (sample suppliers are protected)

A registered supplier is matched by name (match_key, same rule as bid entry), so when its name is typed in a bid the
bid links to this record instead of creating a second supplier. Similar names are refused until the user confirms.
The TIN is stored ENCRYPTED when a field key is configured (field_crypto.py); BAC Members see it masked.
PhilGEPS reference suppliers are never listed or edited here.
The encoded and the imported (public) record of one business are shown as ONE supplier (supplier_groups.py); an edit goes
to its main record, and a new name to all its records so that they stay together.
"""

import re

from flask import Blueprint, current_app, g, jsonify, request

import field_crypto
from auth import require_role
from db import get_db_connection
from procurement_api import (ApiError, ValidationError, RETRYABLE_ERRNOS, clean_text, json_error, log_activity,
                             normalize_key, run_write)
from public_registry import published_award_counts
from supplier_groups import load_groups
from workflow_api import _similar_suppliers, find_supplier_by_key

suppliers_bp = Blueprint("suppliers", __name__)

STAFF_ROLES = ("secretariat", "member", "admin")
CITY_SOURCES = ("sample", "encoded", "public")
TIN_PATTERN = re.compile(r"^\d{3}-\d{3}-\d{3}(-\d{3,5})?$")
REG_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ./-]{0,39}$")
MAX_REPS = 5


def validate_supplier(payload):
    errors = {}
    c = {
        "name": clean_text(payload, "name", errors, label="Business name", max_len=255),
        "address": clean_text(payload, "address", errors, label="Address", max_len=255),
        "city": clean_text(payload, "city", errors, label="City / municipality", max_len=100),
        "province": clean_text(payload, "province", errors, label="Province", max_len=100),
        "reg": clean_text(payload, "philgepsRegNo", errors, label="PhilGEPS registration no.", max_len=40,
                          required=False),
    }
    if c["reg"] and not REG_PATTERN.match(c["reg"]):
        errors["philgepsRegNo"] = "PhilGEPS registration no. may contain letters, numbers, spaces and . / - only."
    tin = clean_text(payload, "tin", errors, label="TIN", max_len=20, required=False)
    if tin and not TIN_PATTERN.match(tin):
        errors["tin"] = "Enter the TIN as 000-000-000 or 000-000-000-000."
    c["tin"] = tin
    reps = []
    raw = payload.get("representatives")
    if raw in (None, ""):
        raw = []
    if not isinstance(raw, list) or len(raw) > MAX_REPS:
        errors["representatives"] = f"Enter at most {MAX_REPS} representatives."
    else:
        for i, item in enumerate(raw):
            if not isinstance(item, dict):
                errors["representatives"] = "Each representative needs a name."
                continue
            e = {}
            name = clean_text(item, "name", e, label="Representative name", max_len=255)
            position = clean_text(item, "position", e, label="Position", max_len=100, required=False) \
                or "Authorized Representative"
            if e:
                errors["representatives"] = "Each representative needs a name (and a position of up to 100 characters)."
            elif name:
                reps.append((name, position))
    c["reps"] = reps
    if errors:
        raise ValidationError(errors)
    return c


def _tin_taken(cur, tin, exclude_ids=()):
    """TINs are encrypted with a random IV, so they cannot be compared in SQL: decrypt and compare here."""
    cur.execute("SELECT supplier_id, name, tin FROM suppliers WHERE tin IS NOT NULL AND tin <> '' "
                "AND data_source IN ('sample', 'encoded', 'public')")
    for r in cur.fetchall():
        if r["supplier_id"] in exclude_ids:
            continue
        if field_crypto.safe_decrypt(r["tin"]) == tin:
            return r["name"]
    return None


def _save_reps(cur, supplier_id, reps):
    cur.execute("DELETE FROM supplier_representatives WHERE supplier_id = %s", (supplier_id,))
    for name, position in reps:
        key = normalize_key(name)
        cur.execute("SELECT person_id FROM persons WHERE match_key = %s ORDER BY person_id LIMIT 1", (key,))
        row = cur.fetchone()
        if row:
            person_id = row["person_id"]
        else:
            cur.execute("INSERT INTO persons (full_name, match_key) VALUES (%s, %s)", (name, key))
            person_id = cur.lastrowid
        cur.execute("SELECT COUNT(*) AS n FROM supplier_representatives WHERE supplier_id = %s AND person_id = %s",
                    (supplier_id, person_id))
        if not int(cur.fetchone()["n"]):
            cur.execute("INSERT INTO supplier_representatives (supplier_id, person_id, position) VALUES (%s, %s, %s)",
                        (supplier_id, person_id, position))


def _supplier_json(cur, row, role):
    tin = field_crypto.safe_decrypt(row["tin"])
    cur.execute("SELECT p.full_name, r.position FROM supplier_representatives r JOIN persons p "
                "ON p.person_id = r.person_id WHERE r.supplier_id = %s ORDER BY p.full_name", (row["supplier_id"],))
    reps = [{"name": r["full_name"], "position": r["position"]} for r in cur.fetchall()]
    return {"id": row["supplier_id"], "name": row["name"], "address": row["address"], "city": row["city"],
            "province": row["province"], "tin": tin if role in ("secretariat", "admin") else field_crypto.mask_tin(tin),
            "philgepsRegNo": row["philgeps_reg_no"], "dataSource": row["data_source"],
            "editable": row["data_source"] in ("encoded", "public"), "representatives": reps,
            "bids": int(row.get("bid_count") or 0), "awards": int(row.get("award_count") or 0)}


@suppliers_bp.route("/api/suppliers", methods=["GET"])
@require_role(*STAFF_ROLES)
def list_suppliers():
    conn = get_db_connection()
    try:
        cur = conn.cursor(dictionary=True)
        cur.execute("SELECT s.supplier_id, s.name, s.match_key, s.address, s.city, s.province, s.tin, "
                    "s.philgeps_reg_no, s.data_source, "
                    "(SELECT COUNT(*) FROM bids b WHERE b.supplier_id = s.supplier_id) AS bid_count, "
                    "(SELECT COUNT(*) FROM award_notices a WHERE a.supplier_id = s.supplier_id) AS award_count "
                    "FROM suppliers s WHERE s.data_source IN ('sample', 'encoded', 'public') ORDER BY s.name, s.supplier_id")
        rows = cur.fetchall()
        out = [_supplier_json(cur, r, g.user["role"]) for r in rows]
        # Same source of truth as the Public Portal: how many PUBLISHED awards each supplier has there.
        public = published_award_counts(conn)
        groups = load_groups(cur)
    except Exception:
        current_app.logger.exception("Supplier list failed")
        return json_error("Could not load the suppliers.", 500)
    finally:
        conn.close()
    # One business can have a copy in 'sample' and another in 'encoded' (the two data sources are kept apart on
    # purpose), or - from older data - two rows in one source. Flag them; never merge, hide or delete a record.
    keys = {}
    for row, item in zip(rows, out):
        key = row["match_key"] or normalize_key(row["name"])
        item["matchKey"] = key
        keys.setdefault(key, []).append(item)
    by_id = {item["id"]: item for item in out}
    for item in out:
        twins = [t for t in keys[item["matchKey"]] if t["id"] != item["id"]]
        item["publicAwards"] = public.get(item["id"], 0)
        item["sameBusinessAs"] = [{"id": t["id"], "dataSource": t["dataSource"]} for t in twins]
        item["duplicateInSource"] = any(t["dataSource"] == item["dataSource"] for t in twins)
    # The records of one business become one line: its main record, with the bids and awards of all of them.
    merged = []
    for item in out:
        ids = groups.ids(item["id"])
        if ids[0] != item["id"]:
            continue
        item["recordIds"] = ids
        for other in (by_id[i] for i in ids[1:]):
            for k in ("bids", "awards", "publicAwards"):
                item[k] += other[k]
            for k in ("tin", "philgepsRegNo", "representatives"):
                item[k] = item[k] or other[k]
            if not (item["address"] or item["city"] or item["province"]):
                item.update({k: other[k] for k in ("address", "city", "province")})
        item["sources"] = sorted({by_id[i]["dataSource"] for i in ids})
        item["sameBusinessAs"] = [t for t in item["sameBusinessAs"] if t["id"] not in ids]
        merged.append(item)
    records, out = len(out), merged
    summary = {"records": records, "distinctBusinesses": len(keys),
               "listedOnPublicPortal": sum(1 for i in out if i["publicAwards"] > 0),
               "duplicateInSource": sum(1 for i in out if i["duplicateInSource"])}
    resp = jsonify({"status": "success", "suppliers": out, "summary": summary, "encryption": field_crypto.enabled(),
                    "canEdit": g.user["role"] == "secretariat"})
    resp.headers["Cache-Control"] = "no-store"
    return resp


def _respond(transaction, label, ok_status=200):
    try:
        result = run_write(transaction)
    except ValidationError as exc:
        return json_error("Please correct the highlighted fields. Nothing was saved.", 400, errors=exc.errors)
    except ApiError as exc:
        return json_error(exc.message, exc.status, **exc.extra)
    except Exception as exc:
        if getattr(exc, "errno", None) in RETRYABLE_ERRNOS:
            return json_error("The system is busy. Please try again. Nothing was saved.", 503)
        current_app.logger.exception("Supplier action '%s' failed", label)
        return json_error(f"Could not save ({label}). Nothing was saved.", 500)
    body = {"status": "success", "message": result.pop("message")}
    body.update(result)
    return jsonify(body), ok_status


def _payload():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        raise ValidationError({"body": "Request body must be JSON."})
    return payload


def _fetch_one(cur, supplier_id):
    cur.execute("SELECT s.supplier_id, s.name, s.address, s.city, s.province, s.tin, s.philgeps_reg_no, "
                "s.data_source, 0 AS bid_count, 0 AS award_count FROM suppliers s WHERE s.supplier_id = %s",
                (supplier_id,))
    return _supplier_json(cur, cur.fetchone(), g.user["role"])


@suppliers_bp.route("/api/suppliers", methods=["POST"])
@require_role("secretariat")
def register_supplier():
    def tx(cur):
        payload = _payload()
        c = validate_supplier(payload)
        key = normalize_key(c["name"])
        if not key:
            raise ValidationError({"name": "Enter the business name."})
        same = find_supplier_by_key(cur, "encoded", key)
        if same:
            raise ValidationError({"name": f"Already registered as \"{same['name']}\"."})
        if c["tin"]:
            owner = _tin_taken(cur, c["tin"])
            if owner:
                raise ValidationError({"tin": f"This TIN is already registered to \"{owner}\"."})
        if payload.get("confirmSimilar") is not True:
            similar = _similar_suppliers(cur, [c["name"]], "encoded")
            if similar:
                raise ApiError(f"\"{c['name']}\" looks like the registered supplier \"{similar[0][1]}\". Check that "
                               "this is a different business, then confirm. Nothing was saved.", 409,
                               code="similar_supplier", similar=[{"entered": a, "existing": b} for a, b in similar])
        cur.execute("INSERT INTO suppliers (name, match_key, address, city, province, tin, philgeps_reg_no, "
                    "data_source, verified_same_as_id) VALUES (%s, %s, %s, %s, %s, %s, %s, 'encoded', NULL)",
                    (c["name"], key, c["address"], c["city"], c["province"], field_crypto.encrypt(c["tin"]),
                     c["reg"]))
        supplier_id = cur.lastrowid
        _save_reps(cur, supplier_id, c["reps"])
        log_activity(cur, "Supplier registered", f"{c['name']} registered ({c['city']}, {c['province']})."
                     + (" TIN recorded." if c["tin"] else ""), entity_id=supplier_id, entity_type="supplier", tone="ok")
        return {"message": f"{c['name']} registered.", "supplier": _fetch_one(cur, supplier_id)}
    return _respond(tx, "supplier registration", 201)


@suppliers_bp.route("/api/suppliers/<int:supplier_id>", methods=["PUT"])
@require_role("secretariat")
def edit_supplier(supplier_id):
    def tx(cur):
        payload = _payload()
        cur.execute("SELECT supplier_id, name, match_key, data_source FROM suppliers WHERE supplier_id = %s FOR UPDATE",
                    (supplier_id,))
        row = cur.fetchone()
        if row is None or row["data_source"] not in CITY_SOURCES:
            raise ApiError("Supplier not found.", 404)
        if row["data_source"] not in ("encoded", "public"):
            raise ApiError("Sample suppliers are protected and cannot be edited. Nothing was saved.", 409,
                           code="not_editable")
        c = validate_supplier(payload)
        key = normalize_key(c["name"])
        ids = load_groups(cur).ids(supplier_id)
        if key != row["match_key"]:
            same = find_supplier_by_key(cur, row["data_source"], key, exclude_id=supplier_id)
            if same and same["supplier_id"] not in ids:
                raise ValidationError({"name": f"Already registered as \"{same['name']}\"."})
        if c["tin"]:
            owner = _tin_taken(cur, c["tin"], exclude_ids=ids)
            if owner:
                raise ValidationError({"tin": f"This TIN is already registered to \"{owner}\"."})
        cur.execute("UPDATE suppliers SET name = %s, match_key = %s, address = %s, city = %s, province = %s, tin = %s, "
                    "philgeps_reg_no = %s WHERE supplier_id = %s",
                    (c["name"], key, c["address"], c["city"], c["province"], field_crypto.encrypt(c["tin"]), c["reg"],
                     supplier_id))
        for other in ids:
            if other != supplier_id:
                cur.execute("UPDATE suppliers SET name = %s, match_key = %s WHERE supplier_id = %s", (c["name"], key, other))
        _save_reps(cur, supplier_id, c["reps"])
        log_activity(cur, "Supplier updated", f"{c['name']} (was {row['name']}) updated.", entity_id=supplier_id,
                     entity_type="supplier")
        return {"message": f"{c['name']} updated.", "supplier": _fetch_one(cur, supplier_id)}
    return _respond(tx, "supplier edit")


def _year_param():
    raw = (request.args.get("year") or "").strip()
    return int(raw) if raw.isdigit() and 2000 <= int(raw) <= 2100 else None


def _load_profile(supplier_id):
    from supplier_profile import build_profile
    conn = get_db_connection()
    try:
        cur = conn.cursor(dictionary=True, buffered=True)
        return build_profile(cur, supplier_id, _year_param())
    finally:
        conn.close()


@suppliers_bp.route("/api/suppliers/<int:supplier_id>/profile", methods=["GET"])
@require_role(*STAFF_ROLES)
def supplier_profile(supplier_id):
    """Detailed supplier summary: totals, per year, every award and bid, co-bidders, indicators."""
    try:
        data = _load_profile(supplier_id)
    except Exception:
        current_app.logger.exception("Supplier profile failed")
        return jsonify({"status": "error", "message": "Could not load the supplier profile."}), 500
    if data is None:
        return jsonify({"status": "error", "message": "Supplier not found."}), 404
    return jsonify({"status": "success", "profile": data})


@suppliers_bp.route("/api/suppliers/<int:supplier_id>/profile.xlsx", methods=["GET"])
@require_role(*STAFF_ROLES)
def supplier_profile_xlsx(supplier_id):
    from flask import Response
    from openpyxl import Workbook
    from report_xlsx import add_sheet, workbook_bytes
    try:
        p = _load_profile(supplier_id)
    except Exception:
        current_app.logger.exception("Supplier profile export failed")
        return jsonify({"status": "error", "message": "Could not build the supplier profile."}), 500
    if p is None:
        return jsonify({"status": "error", "message": "Supplier not found."}), 404
    t = p["totals"]
    filters = [f"Supplier: {p['name']}"] + ([f"Year: {p['year']}"] if p["year"] else [])
    wb = Workbook()
    summary = [["Supplier", p["name"]], ["Address", p["address"] or "-"],
               ["PhilGEPS registration no.", p["philgepsRegNo"] or "-"],
               ["Representatives", "; ".join(r["name"] for r in p["representatives"]) or "-"],
               ["Bids submitted", t["bids"]], ["Awards won", t["awards"]],
               ["Win rate (%)", t["winRate"] if t["winRate"] is not None else "-"],
               ["Total awarded value (PHP)", t["awardedValue"]], ["Savings vs ABC of its awards (PHP)", t["savings"]],
               ["Share of all awarded value (%)", t["shareOfAllAwards"] if t["shareOfAllAwards"] is not None else "-"],
               ["Indicators for review", " ".join(p["flags"]) or "None"]]
    add_sheet(wb, "Summary", "Supplier Profile", ["Item", "Value"], summary, widths=[38, 70], filters=filters,
              first=True)
    add_sheet(wb, "Awards", "Supplier Profile - Awards",
              ["Reference No.", "Project Title", "Mode", "Year", "NOA No.", "Award Date", "ABC (PHP)",
               "Contract Amount (PHP)"],
              [[a["id"], a["title"], a["mode"], a["year"], a["noaNo"], a["awardDate"], a["abc"], a["amount"]]
               for a in p["awards"]], money_cols=(6, 7), widths=[18, 60, 30, 8, 22, 12, 16, 18], filters=filters,
              totals=True, signatures=False)
    add_sheet(wb, "Bids", "Supplier Profile - Bids",
              ["Reference No.", "Project Title", "Mode", "Year", "Bid Amount (PHP)", "Rank", "Bids Received", "Won",
               "Status"],
              [[b["id"], b["title"], b["mode"], b["year"], b["amount"], b["rank"], b["bidsReceived"],
                "Yes" if b["won"] else "No", b["status"]] for b in p["bids"]],
              money_cols=(4,), widths=[18, 60, 30, 8, 16, 8, 10, 8, 20], filters=filters, signatures=False)
    add_sheet(wb, "Co-bidders", "Supplier Profile - Suppliers that bid in the same procurements",
              ["Supplier", "Times bid together", "Times they won"],
              [[c["name"], c["times"], c["theyWon"]] for c in p["coBidders"]], widths=[50, 18, 16], filters=filters,
              signatures=False)
    safe = "".join(ch if ch.isalnum() else "_" for ch in p["name"])[:40]
    return Response(workbook_bytes(wb), mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f'attachment; filename="Supplier_Profile_{safe}.xlsx"',
                             "Cache-Control": "no-store"})
