"""
backend/import_public_records.py - Import REAL City of Santa Rosa procurement records from the PhilGEPS open data.

    python backend\\import_public_records.py data\\santa_rosa_philgeps_2024_2025.xlsx            (import)
    python backend\\import_public_records.py data\\santa_rosa_philgeps_2024_2025.xlsx --dry-run  (check only)

Source: PhilGEPS Open Data (https://philgeps.gov.ph/CmsHomePages/open-data), quarterly datasets, filtered to the
procuring entity "CITY OF SANTA ROSA, LAGUNA". The workbook's "Procurements" sheet has one row per bid notice.

What it saves (all with data_source = 'public', so the records are never mixed up with sample or encoded ones):
  * procurements      reference_no "PG-<PhilGEPS bid ref>", title, end-user unit (taken from "for the use of ..."
                      in the title when present), class, category, mode, ABC, fiscal year = year published
  * bid_notices       PhilGEPS reference, published date, closing date (bids received stays unknown)
  * suppliers + bids + award_notices   ONLY for notices that show an awardee on PhilGEPS: the awardee is saved as the
                      rank-1 bid at the contract amount and the Notice of Award copies it. Losing bids are not public,
                      so they are not invented.
  * status            Awarded (award posted), Failed Bidding (PhilGEPS "Failed"), archived (PhilGEPS "Cancelled"),
                      otherwise "Posted (ITB/RFQ)": the BAC Secretariat can complete these with the bids, resolution
                      and award from its own files, through the normal workflow.

Safe to re-run: a notice whose reference number already exists is skipped. One transaction: any error rolls
everything back. BACK UP THE DATABASE FIRST. It asks for a MariaDB account that may alter tables (normally root),
because the first run adds 'public' to the data_source columns when they are ENUMs.
"""

import argparse
import getpass
import re
import sys
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

DATA_SOURCE = "public"
EXPECTED_DATABASE = "procurement_db_frontend_test"
REF_PREFIX = "PG-"
SHEET = "Procurements"

MODE_NAMES = {   # PhilGEPS wording -> name used in the system (procurement_modes.name), is_competitive
    "Public Bidding": ("Public Bidding", 1),
    "Negotiated Procurement - Small Value Procurement (Sec. 53.9)": ("Small Value Procurement (Sec. 53.9)", 0),
    "Negotiated Procurement - Two Failed Biddings (Sec. 53.1)": ("Negotiated Procurement (Two Failed Biddings)", 0),
    "Negotiated Procurement - NGO Participation (Sec. 53.11)": ("Negotiated Procurement (NGO Participation)", 0),
}
CLASS_NAMES = {"Goods": "Goods", "Goods - General Support Services": "Goods", "Civil Works": "Infrastructure",
               "Consulting Services": "Consulting Services"}
UNIT_RE = re.compile(r"for the use of (?:the )?(.+?)(?:,| for | at | in |$)", re.IGNORECASE)
DEFAULT_UNIT = "Not stated in the PhilGEPS notice"
COLUMNS = ("PhilGEPS Bid Ref. No.", "Project Title", "Classification", "Mode of Procurement", "Business Category",
           "ABC (PHP)", "Published Date", "Closing Date", "Contract Duration", "Notice Status", "Awardee",
           "Contract Amount (PHP)", "Award Date")


class ImportProblem(Exception):
    pass


def _key(text):
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]", " ", (text or "").lower())).strip()


def _date(value):
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()[:10]
    for fmt in ("%Y-%m-%d", "%d/%m/%Y"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            pass
    return None


def _money(value):
    if value in (None, ""):
        return None
    try:
        return Decimal(str(value).replace(",", "")).quantize(Decimal("0.01"))
    except InvalidOperation:
        return None


def end_user_unit(title):
    m = UNIT_RE.search(title or "")
    unit = m.group(1).strip(" .") if m else ""
    return unit[:150] if unit else DEFAULT_UNIT


def read_workbook(path):
    from openpyxl import load_workbook
    wb = load_workbook(path, read_only=True, data_only=True)
    if SHEET not in wb.sheetnames:
        raise ImportProblem(f'The workbook has no "{SHEET}" sheet.')
    rows = wb[SHEET].iter_rows(values_only=True)
    header = [str(h).strip() if h is not None else "" for h in next(rows)]
    missing = [c for c in COLUMNS if c not in header]
    if missing:
        raise ImportProblem("Missing columns: " + ", ".join(missing))
    return [dict(zip(header, r)) for r in rows if any(v not in (None, "") for v in r)]


def _one(cur, sql, params):
    cur.execute(sql, params)
    return cur.fetchone()


def _ensure_mode(cur, name, competitive, cache):
    if name not in cache:
        row = _one(cur, "SELECT mode_id FROM procurement_modes WHERE name = %s", (name,))
        if row is None:
            cur.execute("INSERT INTO procurement_modes (name, is_competitive) VALUES (%s, %s)", (name, competitive))
            cache[name] = cur.lastrowid
        else:
            cache[name] = row[0]
    return cache[name]


def _ensure_category(cur, name, cache):
    if not name:
        return None
    if name not in cache:
        row = _one(cur, "SELECT category_id FROM categories WHERE name = %s", (name,))
        if row is None:
            cur.execute("INSERT INTO categories (name) VALUES (%s)", (name,))
            cache[name] = cur.lastrowid
        else:
            cache[name] = row[0]
    return cache[name]


def _ensure_supplier(cur, name, cache):
    key = _key(name)
    if key not in cache:
        row = _one(cur, "SELECT supplier_id FROM suppliers WHERE data_source = %s AND match_key = %s",
                   (DATA_SOURCE, key))
        if row is None:
            cur.execute("INSERT INTO suppliers (name, match_key, address, city, province, tin, philgeps_reg_no, "
                        "data_source, verified_same_as_id) VALUES (%s, %s, %s, %s, %s, NULL, NULL, %s, NULL)",
                        (name, key, "", "", "", DATA_SOURCE))
            cache[key] = cur.lastrowid
        else:
            cache[key] = row[0]
    return cache[key]


def import_rows(cur, rows, entity_id):
    """Saves the rows; returns counts. The caller commits or rolls back."""
    stats = {"read": len(rows), "procurements": 0, "skipped_existing": 0, "awards": 0, "failed": 0,
             "cancelled": 0, "suppliers": 0}
    modes, cats, sups = {}, {}, {}
    by_ref = {}
    for r in rows:                                     # a notice with 2 awarded lots is 2 rows: group them
        ref = str(r["PhilGEPS Bid Ref. No."] or "").strip()
        if not ref:
            raise ImportProblem("A row has no PhilGEPS bid reference number.")
        by_ref.setdefault(ref, []).append(r)
    for ref, group in by_ref.items():
        r = group[0]
        reference_no = REF_PREFIX + ref
        if _one(cur, "SELECT procurement_id FROM procurements WHERE reference_no = %s", (reference_no,)):
            stats["skipped_existing"] += 1
            continue
        title = re.sub(r"\s+", " ", str(r["Project Title"] or "")).strip()[:500]
        mode_raw = str(r["Mode of Procurement"] or "").strip()
        mode_name, competitive = MODE_NAMES.get(mode_raw, (mode_raw[:100] or "Not stated", 0))
        abc = _money(r["ABC (PHP)"])
        published, closing = _date(r["Published Date"]), _date(r["Closing Date"])
        if not title or abc is None or published is None:
            raise ImportProblem(f"{ref}: title, ABC and published date are required.")
        awards = [g for g in group if (g.get("Awardee") or "").strip() and _money(g["Contract Amount (PHP)"])]
        status_raw = str(r["Notice Status"] or "").strip()
        status = ("Awarded" if awards else "Failed Bidding" if status_raw == "Failed" else "Posted (ITB/RFQ)")
        duration = str(r["Contract Duration"] or "").strip()
        timeline = f"{duration} calendar days" if duration.isdigit() and duration != "0" else None
        cur.execute("INSERT INTO procurements (reference_no, title, procuring_entity_id, end_user_unit, "
                    "procurement_class, category_id, mode_id, abc, control_no, target_timeline, fiscal_year, status, "
                    "data_source, created_by, updated_by) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, NULL, %s, %s, %s, "
                    "%s, NULL, NULL)",
                    (reference_no, title, entity_id, end_user_unit(title),
                     CLASS_NAMES.get(str(r["Classification"] or "").strip(), "Goods"),
                     _ensure_category(cur, str(r["Business Category"] or "").strip()[:100], cats),
                     _ensure_mode(cur, mode_name, competitive, modes), abc, timeline, published.year, status,
                     DATA_SOURCE))
        pid = cur.lastrowid
        stats["procurements"] += 1
        if status_raw == "Cancelled":
            cur.execute("UPDATE procurements SET archived_at = NOW() WHERE procurement_id = %s", (pid,))
            stats["cancelled"] += 1
        if status == "Failed Bidding":
            stats["failed"] += 1
        cur.execute("INSERT INTO bid_notices (procurement_id, notice_type, philgeps_ref, published_date, "
                    "submission_deadline, bids_received, posted_by) VALUES (%s, %s, %s, %s, %s, NULL, NULL)",
                    (pid, "ITB" if competitive else "RFQ", ref, published, closing))
        notice_id = cur.lastrowid
        bid_of = {}
        for lot, a in enumerate(awards, start=1):
            before = len(sups)
            sid = _ensure_supplier(cur, str(a["Awardee"]).strip()[:255], sups)
            stats["suppliers"] += len(sups) - before
            amount = _money(a["Contract Amount (PHP)"])
            if sid in bid_of:    # same supplier won another lot: one bid per supplier per notice (uq_bids_supplier_per_notice)
                bid_id = bid_of[sid]
                cur.execute("UPDATE bids SET bid_amount = bid_amount + %s WHERE bid_id = %s", (amount, bid_id))
            else:
                cur.execute("INSERT INTO bids (procurement_id, notice_id, supplier_id, bid_amount, rank_no, recorded_by) "
                            "VALUES (%s, %s, %s, %s, 1, NULL)", (pid, notice_id, sid, amount))
                bid_id = bid_of[sid] = cur.lastrowid
            cur.execute("INSERT INTO award_notices (procurement_id, supplier_id, contract_id, bid_id, resolution_id, "
                        "notice_no, bid_reference_no, award_date, published_date, awarded_amount, award_basis, "
                        "mode_as_recorded, lot_no, lot_description, lot_quantity, certified_by_person_id, "
                        "certifier_role, issued_by) VALUES (%s, %s, NULL, %s, NULL, %s, %s, %s, NULL, %s, NULL, %s, "
                        "%s, NULL, NULL, NULL, NULL, NULL)",
                        (pid, sid, bid_id, f"PG-NOA-{ref}-{lot}", ref, _date(a["Award Date"]), amount, mode_raw[:100],
                         lot if len(awards) > 1 else None))
            stats["awards"] += 1
    return stats


def widen_enum(cur, table):
    """Adds 'public' to <table>.data_source when it is an ENUM without it (MariaDB). Returns a note."""
    cur.execute("SELECT COLUMN_TYPE, IS_NULLABLE, COLUMN_DEFAULT FROM information_schema.COLUMNS "
                "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s AND COLUMN_NAME = 'data_source'", (table,))
    row = cur.fetchone()
    if row is None:
        raise ImportProblem(f"{table}.data_source not found. Is this the right database?")
    col_type, nullable, default = row
    col_type = col_type.decode() if isinstance(col_type, bytes) else col_type
    if not col_type.lower().startswith("enum(") or "'public'" in col_type:
        return f"{table}.data_source already accepts 'public'"
    new_type = col_type[:-1] + ",'public')"
    sql = f"ALTER TABLE {table} MODIFY data_source {new_type} {'NULL' if nullable == 'YES' else 'NOT NULL'}"
    if default is not None:
        sql += " DEFAULT '" + str(default).strip("'") + "'"
    cur.execute(sql)
    return f"{table}.data_source: added 'public'"


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("workbook")
    ap.add_argument("--dry-run", action="store_true", help="check and count, then roll back")
    args = ap.parse_args()
    rows = read_workbook(args.workbook)
    print(f"{len(rows)} rows read from {args.workbook}")

    import mysql.connector
    from config import DB_CONFIG
    user = input("MariaDB account that may alter tables [root]: ").strip() or "root"
    password = getpass.getpass(f"Password for {user}: ")
    conn = mysql.connector.connect(**dict(DB_CONFIG, user=user, password=password))
    try:
        cur = conn.cursor()
        cur.execute("SELECT DATABASE()")
        if cur.fetchone()[0] != EXPECTED_DATABASE:
            sys.exit(f"Stopped: not connected to '{EXPECTED_DATABASE}'. Nothing was changed.")
        for table in ("procurements", "suppliers"):    # also on a dry run: the test inserts need it (adds a value only)
            print(widen_enum(cur, table))
        cur.execute("SELECT setting_value FROM system_settings WHERE setting_key = 'home_procuring_entity_id'")
        row = cur.fetchone()
        if not row:
            sys.exit("Set the City (home procuring entity) in System Administration first. Nothing was changed.")
        conn.commit()    # end the read transaction the SELECTs above opened (autocommit is off)
        conn.start_transaction()
        stats = import_rows(cur, rows, int(row[0]))
        if args.dry_run:
            conn.rollback()
            print("DRY RUN - nothing saved.")
        else:
            conn.commit()
        for k, v in stats.items():
            print(f"  {k:18} {v}")
        if not args.dry_run:
            print("Done. Open the Knowledge Graph and press Sync (or edit any record) to refresh the Neo4j copy.")
    except ImportProblem as exc:
        conn.rollback()
        sys.exit(f"Stopped: {exc} Nothing was saved.")
    finally:
        conn.close()


if __name__ == "__main__":
    main()
