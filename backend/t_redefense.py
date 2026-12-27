"""
backend/t_redefense.py - ISOLATED, SIMULATED tests for the redefense changes (2026-12-20).

Run from backend/:   python t_redefense.py

Covers
  I. import_public_records.import_rows: procurements, notices, awards, suppliers, cancelled, failed, re-run skip
  D. Dashboard: year filter, years list, no follow-up alerts for imported records, supplier id on flags
  S. Supplier profile JSON and Excel; supplier summary Excel
  Y. Knowledge graph by fiscal year; compressed answers
  X. Exports: PMR with filters + official header, dashboard Excel, graph Excel, filter options
Same SQLite stand-in as t_features.py (MariaDB is never touched).
"""
import gzip
import json
import os
import re
import sqlite3
import sys
import tempfile
import types
import zipfile
from datetime import date, datetime, timedelta
from decimal import Decimal

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
if "db" in sys.modules:
    sys.exit("TEST SAFETY: the real db module is already imported; run this file on its own.")

TMP = tempfile.mkdtemp(prefix="bacpms-redefense-")
DB_FILE = os.path.join(TMP, "test.sqlite")
sqlite3.register_converter("TIMESTAMP", lambda b: datetime.fromisoformat(b.decode()))
sqlite3.register_converter("DATE", lambda b: date.fromisoformat(b.decode()[:10]))
sqlite3.register_adapter(datetime, lambda d: d.strftime("%Y-%m-%d %H:%M:%S"))
sqlite3.register_adapter(date, lambda d: d.isoformat())
sqlite3.register_adapter(Decimal, str)


class FakeCursor:
    def __init__(self, conn, dictionary):
        self._c, self._dict = conn.cursor(), dictionary
        self.lastrowid, self.rowcount = None, -1

    def execute(self, sql, params=()):
        s = sql.strip()
        if s.upper().startswith("SET SESSION"):
            return
        s = s.replace("%s", "?").replace(" FOR UPDATE", "").replace("NOW()", "datetime('now','localtime')")
        s = re.sub(r"SELECT DATABASE\(\)", "SELECT 'procurement_db_frontend_test'", s)
        try:
            self._c.execute(s, tuple(params))
        except sqlite3.IntegrityError as exc:
            err = Exception(str(exc))
            err.errno = 1062 if "UNIQUE" in str(exc) else 1048
            raise err
        except sqlite3.OperationalError as exc:
            if "no such table" in str(exc):
                err = Exception(str(exc))
                err.errno = 1146
                raise err
            raise
        self.lastrowid, self.rowcount = self._c.lastrowid, self._c.rowcount

    def _row(self, r):
        if r is None or not self._dict:
            return r
        return {d[0]: v for d, v in zip(self._c.description, r)}

    def fetchone(self):
        return self._row(self._c.fetchone())

    def fetchall(self):
        return [self._row(r) for r in self._c.fetchall()]

    def close(self):
        self._c.close()


class FakeConnection:
    def __init__(self):
        self._conn = sqlite3.connect(DB_FILE, detect_types=sqlite3.PARSE_DECLTYPES, timeout=10,
                                     check_same_thread=False)
        self.autocommit = True

    def cursor(self, dictionary=False, buffered=False):
        return FakeCursor(self._conn, dictionary)

    def commit(self):
        self._conn.commit()

    def rollback(self):
        self._conn.rollback()

    def close(self):
        self._conn.close()


fake_db = types.ModuleType("db")
fake_db.get_db_connection = FakeConnection
sys.modules["db"] = fake_db

SCHEMA = """
CREATE TABLE users (user_id INTEGER PRIMARY KEY, username TEXT UNIQUE, full_name TEXT, email TEXT UNIQUE,
  password_hash TEXT, role TEXT, status TEXT, failed_login_count INTEGER DEFAULT 0,
  locked_until TIMESTAMP, last_login_at TIMESTAMP, email_hash TEXT);
CREATE TABLE activity_log (log_id INTEGER PRIMARY KEY, user_id INTEGER, actor_label TEXT, action TEXT,
  detail TEXT, tone TEXT, entity_type TEXT, entity_id INTEGER, ip_address TEXT,
  created_at TIMESTAMP DEFAULT (datetime('now','localtime')));
CREATE TABLE system_settings (setting_key TEXT PRIMARY KEY, setting_value TEXT, updated_by INTEGER);
CREATE TABLE procuring_entities (entity_id INTEGER PRIMARY KEY, name TEXT, match_key TEXT, city TEXT, province TEXT);
CREATE TABLE procurement_modes (mode_id INTEGER PRIMARY KEY, name TEXT, is_competitive INTEGER);
CREATE TABLE categories (category_id INTEGER PRIMARY KEY, name TEXT);
CREATE TABLE procurements (procurement_id INTEGER PRIMARY KEY, reference_no TEXT
  CONSTRAINT uq_procurements_reference UNIQUE, title TEXT,
  procuring_entity_id INTEGER, end_user_unit TEXT, procurement_class TEXT, category_id INTEGER,
  mode_id INTEGER, abc NUMERIC, control_no TEXT, target_timeline TEXT, fiscal_year INTEGER, status TEXT,
  data_source TEXT, created_by INTEGER, updated_by INTEGER, created_at TIMESTAMP DEFAULT (datetime('now','localtime')),
  updated_at TIMESTAMP DEFAULT (datetime('now','localtime')), archived_at TIMESTAMP, archived_by INTEGER);
CREATE TABLE bid_notices (notice_id INTEGER PRIMARY KEY, procurement_id INTEGER, notice_type TEXT,
  philgeps_ref TEXT, published_date DATE, submission_deadline DATE, bids_received INTEGER, posted_by INTEGER);
CREATE TABLE suppliers (supplier_id INTEGER PRIMARY KEY, name TEXT, match_key TEXT, address TEXT NOT NULL,
  city TEXT NOT NULL, province TEXT NOT NULL, tin TEXT, philgeps_reg_no TEXT, data_source TEXT, verified_same_as_id INTEGER);
CREATE TABLE bids (bid_id INTEGER PRIMARY KEY, procurement_id INTEGER, supplier_id INTEGER, notice_id INTEGER,
  bid_amount NUMERIC, rank_no INTEGER, recorded_by INTEGER, UNIQUE (notice_id, supplier_id));
CREATE TABLE bac_resolutions (resolution_id INTEGER PRIMARY KEY, procurement_id INTEGER, resolution_no TEXT UNIQUE,
  recommendation TEXT, recommended_bid_id INTEGER, post_qualification_done INTEGER, resolution_date DATE, logged_by INTEGER);
CREATE TABLE contracts (contract_id INTEGER PRIMARY KEY, contract_no TEXT UNIQUE, contract_date DATE);
CREATE TABLE award_notices (award_id INTEGER PRIMARY KEY, procurement_id INTEGER, supplier_id INTEGER,
  contract_id INTEGER, bid_id INTEGER, resolution_id INTEGER, notice_no TEXT UNIQUE, bid_reference_no TEXT,
  award_date DATE, published_date DATE, awarded_amount NUMERIC, award_basis TEXT, mode_as_recorded TEXT,
  lot_no INTEGER, lot_description TEXT, lot_quantity TEXT, certified_by_person_id INTEGER, certifier_role TEXT,
  issued_by INTEGER);
CREATE TABLE persons (person_id INTEGER PRIMARY KEY, full_name TEXT, match_key TEXT);
CREATE TABLE annual_procurement_plan (app_id INTEGER PRIMARY KEY, fiscal_year INTEGER NOT NULL, pap_code TEXT NOT NULL,
  title TEXT NOT NULL, end_user_unit TEXT NOT NULL, procurement_class TEXT NOT NULL, mode_id INTEGER NOT NULL,
  abc NUMERIC NOT NULL, fund_source TEXT NOT NULL DEFAULT 'General Fund', budget_class TEXT NOT NULL DEFAULT 'MOOE',
  early_procurement INTEGER NOT NULL DEFAULT 0, sched_posting TEXT, sched_award TEXT, sched_contract TEXT,
  status TEXT NOT NULL DEFAULT 'Draft', remarks TEXT, submitted_at TIMESTAMP, decided_by INTEGER, decided_at TIMESTAMP,
  decision_remarks TEXT, procurement_id INTEGER UNIQUE, created_by INTEGER, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
  updated_by INTEGER, updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, UNIQUE (fiscal_year, pap_code));
CREATE TABLE implementation_docs (impl_id INTEGER PRIMARY KEY, procurement_id INTEGER NOT NULL UNIQUE, doc_type TEXT NOT NULL,
  doc_no TEXT NOT NULL UNIQUE, doc_date DATE NOT NULL, delivery_date DATE, accepted_date DATE, issued_by INTEGER,
  created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE supplier_representatives (supplier_id INTEGER, person_id INTEGER, position TEXT);
CREATE VIEW v_award_graph_records AS SELECT NULL AS award_id, NULL AS procurement_id, NULL AS supplier_id,
  NULL AS bid_id, NULL AS notice_no, NULL AS award_date, NULL AS published_date, NULL AS awarded_amount,
  NULL AS award_basis, NULL AS lot_no, NULL AS contract_id, NULL AS contract_no, NULL AS certifier_id,
  NULL AS certifier_name, NULL AS certifier_role, NULL AS data_source WHERE 0;
"""
DOCS_TABLE = """
CREATE TABLE procurement_documents (document_id INTEGER PRIMARY KEY, procurement_id INTEGER NOT NULL,
  doc_type TEXT NOT NULL, title TEXT NOT NULL, original_name TEXT NOT NULL, stored_name TEXT NOT NULL UNIQUE,
  mime_type TEXT NOT NULL, size_bytes INTEGER NOT NULL, sha256 TEXT NOT NULL, is_public INTEGER NOT NULL DEFAULT 0,
  uploaded_by INTEGER, uploaded_at TIMESTAMP NOT NULL DEFAULT (datetime('now','localtime')), deleted_at TIMESTAMP,
  deleted_by INTEGER);
"""

from werkzeug.security import generate_password_hash  # noqa: E402

PW = {"sec": "SecretariatPass123", "admin": "AdminPass12345", "mem": "MemberPass12345"}
import clock  # noqa: E402  (the system's own "today": Asia/Manila, not the server's clock)
TODAY = clock.today_local()
with sqlite3.connect(DB_FILE) as c:
    c.executescript(SCHEMA)
    for uid, uname, role, pw in ((1, "t_secretariat", "secretariat", PW["sec"]),
                                 (2, "t_admin", "admin", PW["admin"]),
                                 (3, "t_member", "member", PW["mem"])):
        c.execute("INSERT INTO users (user_id, username, full_name, email, password_hash, role, status) "
                  "VALUES (?, ?, ?, ?, ?, ?, 'Active')",
                  (uid, uname, uname.replace("_", " ").title(), uname + "@example.invalid",
                   generate_password_hash(pw, method="scrypt"), role))
    c.execute("INSERT INTO procuring_entities VALUES (1, 'City Government of Santa Rosa', 'city government of santa rosa', "
              "'Santa Rosa', 'Laguna')")
    c.executemany("INSERT INTO procurement_modes VALUES (?, ?, ?)",
                  [(1, "Public Bidding", 1), (2, "Small Value Procurement (Sec. 53.9)", 0)])
    c.executemany("INSERT INTO system_settings (setting_key, setting_value) VALUES (?, ?)",
                  [("active_fiscal_year", "2026"), ("home_procuring_entity_id", "1"), ("require_philgeps_ref", "1"),
                   ("deadline_alert_days", "3")])
    for pid, ref, title, abc in ((100, "SR-2026-001", "Asphalt overlay Brgy. Don Jose", 4850000),
                                 (101, "SR-2026-002", "Office supplies", 450000),
                                 (102, "SR-2026-003", "Medical supplies", 1200000)):
        c.execute("INSERT INTO procurements (procurement_id, reference_no, title, procuring_entity_id, end_user_unit, "
                  "procurement_class, mode_id, abc, fiscal_year, status, data_source) VALUES "
                  "(?, ?, ?, 1, 'City Engineering Office', 'Infrastructure', 1, ?, 2026, 'Pre-Procurement', 'encoded')",
                  (pid, ref, title, abc))

GRAPH = {"runs": 0, "refs": set()}
fake_gs = types.ModuleType("graph_sync")


def _fake_run_sync():
    import graph_api
    conn = FakeConnection()
    try:
        data = graph_api.fetch_sample_graph(conn)
    finally:
        conn.close()
    GRAPH["runs"] += 1
    GRAPH["data"] = data
    return 200, {"status": "success", "totals": {"nodes": len(data["procurements"])}}


fake_gs.run_sync = _fake_run_sync
sys.modules["graph_sync"] = fake_gs

import graph_autosync  # noqa: E402

graph_autosync.RETRY_DELAYS = (0.2,)
import documents_api  # noqa: E402
from pathlib import Path  # noqa: E402

documents_api.UPLOAD_DIR = Path(TMP) / "uploads"
import app as app_module  # noqa: E402

flask_app = app_module.app
flask_app.config["TESTING"] = True

RESULTS = []
SKIPPED = []          # optional checks that could not run on this computer (shown in the TOTAL line)


def check(name, ok, detail=""):
    RESULTS.append(bool(ok))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + ("" if ok else f"  -> {detail}"))


H = {"X-Requested-With": "fetch"}


def login(client, username, password, role):
    return client.post("/api/login", json={"username": username, "password": password, "role": role}, headers=H)


def q(sql, params=()):
    with sqlite3.connect(DB_FILE, detect_types=sqlite3.PARSE_DECLTYPES) as c:
        return c.execute(sql, params).fetchall()


def registry_row(client, ref):
    return next((r for r in client.get("/api/procurements").get_json()["procurements"] if r["id"] == ref), None)


sec, mem, adm, anon = (flask_app.test_client() for _ in range(4))
assert login(sec, "t_secretariat", PW["sec"], "BAC Secretariat").status_code == 200
assert login(mem, "t_member", PW["mem"], "BAC Member").status_code == 200
assert login(adm, "t_admin", PW["admin"], "Super Admin").status_code == 200

import io as _io  # noqa: E402
from openpyxl import load_workbook  # noqa: E402
import import_public_records as ipr  # noqa: E402


def xlsx_text(resp):
    wb = load_workbook(_io.BytesIO(resp.data))
    return wb, " | ".join(str(c.value) for ws in wb for row in ws.iter_rows() for c in row if c.value is not None)


# ============================================================================================
print("=== I. Import of public records ===")
ROWS = [
    {"PhilGEPS Bid Ref. No.": "1001", "Project Title": "Supply of Office Supplies for the use of City Health Office",
     "Classification": "Goods", "Mode of Procurement": "Negotiated Procurement - Small Value Procurement (Sec. 53.9)",
     "Business Category": "General Merchandise", "ABC (PHP)": 100000, "Published Date": date(2024, 2, 1),
     "Closing Date": date(2024, 2, 8), "Contract Duration": "30", "Notice Status": "Awarded",
     "Awardee": "ACME TRADING", "Contract Amount (PHP)": 95000, "Award Date": date(2024, 2, 20)},
    {"PhilGEPS Bid Ref. No.": "1002", "Project Title": "Food packs", "Classification": "Goods",
     "Mode of Procurement": "Public Bidding", "Business Category": "Food Stuff", "ABC (PHP)": 2000000,
     "Published Date": date(2025, 3, 1), "Closing Date": date(2025, 3, 20), "Contract Duration": "0",
     "Notice Status": "Awarded", "Awardee": "ACME TRADING", "Contract Amount (PHP)": 1000000,
     "Award Date": date(2025, 4, 2)},
    {"PhilGEPS Bid Ref. No.": "1002", "Project Title": "Food packs", "Classification": "Goods",
     "Mode of Procurement": "Public Bidding", "Business Category": "Food Stuff", "ABC (PHP)": 2000000,
     "Published Date": date(2025, 3, 1), "Closing Date": date(2025, 3, 20), "Contract Duration": "0",
     "Notice Status": "Awarded", "Awardee": "BETA FOODS", "Contract Amount (PHP)": 900000,
     "Award Date": date(2025, 4, 2)},
    {"PhilGEPS Bid Ref. No.": "1003", "Project Title": "Road repair", "Classification": "Civil Works",
     "Mode of Procurement": "Public Bidding", "Business Category": "Construction Projects", "ABC (PHP)": 5000000,
     "Published Date": date(2025, 5, 1), "Closing Date": date(2025, 5, 20), "Contract Duration": "90",
     "Notice Status": "Failed", "Awardee": None, "Contract Amount (PHP)": None, "Award Date": None},
    {"PhilGEPS Bid Ref. No.": "1004", "Project Title": "Cancelled item", "Classification": "Goods",
     "Mode of Procurement": "Negotiated Procurement - Small Value Procurement (Sec. 53.9)",
     "Business Category": "General Merchandise", "ABC (PHP)": 50000, "Published Date": date(2024, 6, 1),
     "Closing Date": date(2024, 6, 8), "Contract Duration": "10", "Notice Status": "Cancelled", "Awardee": None,
     "Contract Amount (PHP)": None, "Award Date": None},
    {"PhilGEPS Bid Ref. No.": "1005", "Project Title": "Medicines", "Classification": "Goods",
     "Mode of Procurement": "Negotiated Procurement - Small Value Procurement (Sec. 53.9)",
     "Business Category": "Drugs and Medicines", "ABC (PHP)": 300000, "Published Date": date(2025, 7, 1),
     "Closing Date": date(2025, 7, 8), "Contract Duration": "15", "Notice Status": None, "Awardee": None,
     "Contract Amount (PHP)": None, "Award Date": None},
]
conn = FakeConnection()
cur = conn.cursor()
stats = ipr.import_rows(cur, ROWS, 1)
conn.commit()
check("5 procurements saved (2 rows of one notice grouped)", stats["procurements"] == 5, stats)
check("3 awards and 2 suppliers saved", stats["awards"] == 3 and stats["suppliers"] == 2, stats)
check("data_source is 'public' for all imported rows",
      q("SELECT COUNT(*) FROM procurements WHERE reference_no LIKE 'PG-%' AND data_source='public'")[0][0] == 5)
check("end-user unit taken from 'for the use of'",
      q("SELECT end_user_unit FROM procurements WHERE reference_no='PG-1001'")[0][0] == "City Health Office")
check("statuses: Awarded / Failed Bidding / Posted",
      dict(q("SELECT reference_no, status FROM procurements WHERE reference_no LIKE 'PG-%'")) ==
      {"PG-1001": "Awarded", "PG-1002": "Awarded", "PG-1003": "Failed Bidding", "PG-1004": "Posted (ITB/RFQ)",
       "PG-1005": "Posted (ITB/RFQ)"})
check("cancelled notice is archived", q("SELECT archived_at IS NOT NULL FROM procurements WHERE reference_no='PG-1004'")[0][0] == 1)
check("Civil Works -> Infrastructure", q("SELECT procurement_class FROM procurements WHERE reference_no='PG-1003'")[0][0] == "Infrastructure")
check("fiscal year = year published", q("SELECT fiscal_year FROM procurements WHERE reference_no='PG-1002'")[0][0] == 2025)
check("award copies a rank-1 bid", q("SELECT COUNT(*) FROM award_notices a JOIN bids b ON b.bid_id=a.bid_id "
                                     "WHERE b.rank_no=1 AND a.notice_no LIKE 'PG-NOA-%'")[0][0] == 3)
check("bids received stays unknown", q("SELECT COUNT(*) FROM bid_notices WHERE philgeps_ref='1001' AND bids_received IS NULL")[0][0] == 1)
stats2 = ipr.import_rows(cur, ROWS, 1)
conn.commit()
check("re-run skips existing notices", stats2["procurements"] == 0 and stats2["skipped_existing"] == 5, stats2)
two = [dict(ROWS[1], **{"PhilGEPS Bid Ref. No.": "2001", "Contract Amount (PHP)": 100000}),
       dict(ROWS[1], **{"PhilGEPS Bid Ref. No.": "2001", "Contract Amount (PHP)": 250000})]
stats3 = ipr.import_rows(cur, two, 1)
check("same supplier winning 2 lots: 1 bid (summed), 2 awards",
      tuple(cur.execute("SELECT COUNT(*), SUM(bid_amount) FROM bids b JOIN bid_notices n ON n.notice_id=b.notice_id "
        "WHERE n.philgeps_ref='2001'") or cur.fetchone()) == (1, 350000) and stats3["awards"] == 2, stats3)
conn.rollback()    # keep the later checks on the original 5 notices
bad = [dict(ROWS[0], **{"PhilGEPS Bid Ref. No.": "9", "ABC (PHP)": None})]
try:
    ipr.import_rows(cur, bad, 1)
    check("row without ABC is refused", False)
except ipr.ImportProblem:
    check("row without ABC is refused", True)
conn.rollback()
conn.close()
check("unit default when title has no 'for the use of'", ipr.end_user_unit("Road repair") == ipr.DEFAULT_UNIT)

print("=== D. Dashboard ===")
d_all = sec.get("/api/dashboard", headers=H).get_json()
check("years listed", d_all.get("years") and 2025 in d_all["years"] and 2024 in d_all["years"], d_all.get("years"))
d25 = sec.get("/api/dashboard?year=2025", headers=H).get_json()
check("year filter counts only 2025 records", d25["kpis"]["tracked"] == 3 and d25["year"] == 2025, d25["kpis"])
check("no follow-up alert for imported records",
      not any(f["id"].startswith("PG-") for f in d_all["timeliness"]["followUp"]))
check("supplier rows carry an id", all("id" in s for s in d_all["suppliers"]))
hs = [f for f in d_all["flags"] if f["type"] == "high_share"]
check("high-share flag carries the supplier id", all(f.get("supplierId") for f in hs))

print("=== S. Supplier profile ===")
acme = q("SELECT supplier_id FROM suppliers WHERE name='ACME TRADING'")[0][0]
r = sec.get(f"/api/suppliers/{acme}/profile", headers=H)
p = r.get_json().get("profile", {})
check("profile loads", r.status_code == 200 and p.get("name") == "ACME TRADING", r.status_code)
check("profile totals: 2 awards, 1,095,000", p["totals"]["awards"] == 2 and p["totals"]["awardedValue"] == 1095000.0, p.get("totals"))
check("profile per year", sorted(y["year"] for y in p["perYear"]) == [2024, 2025], p.get("perYear"))
check("co-bidder listed (BETA FOODS in the same procurement)", any(c["name"] == "BETA FOODS" for c in p["coBidders"]), p.get("coBidders"))
check("profile year filter", sec.get(f"/api/suppliers/{acme}/profile?year=2024", headers=H).get_json()["profile"]["totals"]["awards"] == 1)
check("unknown supplier -> 404", sec.get("/api/suppliers/999999/profile", headers=H).status_code == 404)
check("public cannot open a profile", anon.get(f"/api/suppliers/{acme}/profile", headers=H).status_code in (401, 403))
r = sec.get(f"/api/suppliers/{acme}/profile.xlsx", headers=H)
wb, txt = xlsx_text(r)
check("profile Excel has the official header and sheets",
      "CITY OF SANTA ROSA" in txt and "BIDS AND AWARDS COMMITTEE" in txt and wb.sheetnames[:2] == ["Summary", "Awards"], wb.sheetnames)
r = sec.get("/api/reports/suppliers.xlsx?year=2025", headers=H)
wb, txt = xlsx_text(r)
check("supplier summary Excel, filtered by year", r.status_code == 200 and "ACME TRADING" in txt and "Year: 2025" in txt)
r = sec.get("/api/reports/suppliers.xlsx?supplier=beta", headers=H)
wb, txt = xlsx_text(r)
check("supplier summary filtered by supplier", "BETA FOODS" in txt and "ACME TRADING" not in txt)

print("=== X. Exports ===")
r = sec.get("/api/reports/pmr.xlsx?supplier=acme", headers=H)
wb, txt = xlsx_text(r)
check("staff PMR: official header + signature lines", "Republic of the Philippines" in txt and "Prepared by:" in txt and "Noted by:" in txt)
check("staff PMR filtered by supplier", "PG-1001" in txt and "PG-1003" not in txt and "Supplier: acme" in txt)
ws = wb.active
check("PMR is landscape, fit to width", ws.page_setup.orientation == "landscape" and ws.page_setup.fitToWidth == 1)
r = sec.get("/api/reports/pmr.xlsx?year=2025&status=Failed%20Bidding", headers=H)
wb, txt = xlsx_text(r)
check("staff PMR filtered by year + status", "PG-1003" in txt and "PG-1001" not in txt)
r = anon.get("/api/public/reports/pmr.xlsx?year=2024", headers=H)
wb, txt = xlsx_text(r)
check("public PMR export with header + year filter", r.status_code == 200 and "CITY OF SANTA ROSA" in txt and "PG-1001" in txt and "PG-1002" not in txt)
r = sec.get("/api/reports/dashboard.xlsx?year=2025", headers=H)
wb, txt = xlsx_text(r)
check("dashboard Excel has the sheets", r.status_code == 200 and {"Overview", "Indicators", "Suppliers"} <= set(wb.sheetnames), wb.sheetnames)
r = sec.get("/api/reports/graph.xlsx?supplier=acme", headers=H)
wb, txt = xlsx_text(r)
check("graph Excel: relationships of the chosen supplier", r.status_code == 200 and "BID_ON" in txt and "ACME TRADING" in txt and "BETA FOODS" not in txt, txt[:300])
o = sec.get("/api/reports/filter-options", headers=H).get_json()
check("filter options list years and suppliers", 2025 in o["years"] and "ACME TRADING" in o["suppliers"], o)
check("public cannot get the staff exports", anon.get("/api/reports/dashboard.xlsx", headers=H).status_code in (401, 403))

print("=== Y. Knowledge graph: fiscal year, and compressed answers ===")
g_all = sec.get("/api/graph/sample", headers=H).get_json()
g25 = sec.get("/api/graph/sample?year=2025", headers=H).get_json()
g20 = sec.get("/api/graph/sample?year=2020", headers=H).get_json()
check("no year -> all fiscal years", g_all["year"] is None and {2024, 2025} <= {p["fiscalYear"] for p in g_all["procurements"]})
check("year=2025 -> only 2025 procurements", g25["year"] == 2025 and g25["procurements"] and {p["fiscalYear"] for p in g25["procurements"]} == {2025})
ids25 = {p["procurementId"] for p in g25["procurements"]}
check("bids, resolutions and awards belong to the kept procurements",
      g25["bids"] and all(x["procurementId"] in ids25 for k in ("bids", "resolutions", "awards") for x in g25[k]))
check("only suppliers that take part in that year", {s["supplierId"] for s in g25["suppliers"]}
      == {x["supplierId"] for k in ("bids", "awards") for x in g25[k]})
check("counts match the filtered lists", all(g25["counts"][k] == len(g25[k]) for k in ("procurements", "suppliers", "bids", "awards")))
check("every year listed with its number of procurements, whatever year is chosen", g_all["years"] == g25["years"]
      and {y["year"]: y["procurements"] for y in g25["years"]}[2025] == len(g25["procurements"]), g25["years"])
check("the years together are the whole graph", sum(y["procurements"] for y in g_all["years"]) == len(g_all["procurements"]))
check("a year without records -> empty graph, not an error", g20["status"] == "success" and not g20["procurements"] and not g20["suppliers"])
check("invalid year -> 400", all(sec.get(f"/api/graph/{p}?year={y}", headers=H).status_code == 400
                                 for p in ("sample", "neo4j") for y in ("abc", "1", "2025;DROP", "-2025")))
check("public cannot read the graph of a year", anon.get("/api/graph/sample?year=2025", headers=H).status_code in (401, 403))
_, txt = xlsx_text(sec.get("/api/reports/graph.xlsx?year=2024", headers=H))
check("graph Excel follows the year", "PG-1001" in txt and "PG-1002" not in txt)
gz = sec.get("/api/graph/sample", headers=dict(H, **{"Accept-Encoding": "gzip"}))
check("large answers are compressed when the browser accepts it", gz.headers.get("Content-Encoding") == "gzip"
      and json.loads(gzip.decompress(gz.data)) == g_all and int(gz.headers["Content-Length"]) == len(gz.data))
check("and sent as they are otherwise", "Content-Encoding" not in sec.get("/api/graph/sample", headers=H).headers)

print(f"\nTOTAL: {sum(RESULTS)}/{len(RESULTS)} passed  (SIMULATED - SQLite stand-in for MariaDB, no Neo4j)")
sys.exit(0 if all(RESULTS) else 1)
