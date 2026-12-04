"""
backend/t_suppliers_consistency.py - ISOLATED, SIMULATED tests for the Staff "Suppliers" tab vs the Public Portal
supplier lookup (added 2026-12-02).

Run from backend/:   python t_suppliers_consistency.py

Covers: the staff list and the public lookup use the same notion of "listed publicly"; the same business is never
created twice inside one data source (including legacy rows whose match_key is empty); cross-source copies are
flagged, not merged; nothing is deleted or modified by listing.

Safety: same stand-in as t_features.py (SQLite instead of MariaDB, real db.py never imported).
"""
import io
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

TMP = tempfile.mkdtemp(prefix="bacpms-features-")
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
  bid_amount NUMERIC, rank_no INTEGER, recorded_by INTEGER);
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


# ============================================================================================
print("=== S. Staff Suppliers tab vs Public Portal ===")


def run(sql, params=()):
    with sqlite3.connect(DB_FILE) as c:
        cur = c.execute(sql, params)
        return cur.lastrowid


SAMP, ENC = "sample", "encoded"
sup_rows = [  # id, name, match_key, source
    (1, "Astra Builders Corp.", "astra builders", SAMP), (2, "XYZ Construction", "xyz construction", SAMP),
    (3, "Golf Engineering", "golf engineering", SAMP), (4, "Delta Hardware", "delta hardware", SAMP),
    (5, "Astra Builders Corporation", "astra builders", ENC),     # same business, City-registered copy
    (6, "Zeta Trading", None, ENC),                                # legacy row: empty match_key
]
for sid, name, key, src in sup_rows:
    run("INSERT INTO suppliers (supplier_id, name, match_key, address, city, province, data_source) "
        "VALUES (?, ?, ?, 'x', 'Santa Rosa', 'Laguna', ?)", (sid, name, key, src))
# four published awards (3 sample procurements + 1 City-encoded procurement), one award notice each
for pid, ref, src, sup in ((200, "SMP-001", SAMP, 1), (201, "SMP-002", SAMP, 2), (202, "SMP-003", SAMP, 3),
                           (100, "SR-2026-001", ENC, 5)):
    run("DELETE FROM procurements WHERE procurement_id=?", (pid,))
    run("INSERT INTO procurements (procurement_id, reference_no, title, procuring_entity_id, end_user_unit, "
        "procurement_class, mode_id, abc, fiscal_year, status, data_source) VALUES (?, ?, ?, 1, 'Engineering', "
        "'Infrastructure', 1, 1000000, 2026, 'Awarded', ?)", (pid, ref, "Project " + ref, src))
    run("INSERT INTO bid_notices (notice_id, procurement_id, notice_type, philgeps_ref, published_date, "
        "submission_deadline) VALUES (?, ?, 'ITB', '1', ?, ?)", (pid, pid, d0 := (TODAY - timedelta(days=40)).isoformat(),
                                                                (TODAY - timedelta(days=20)).isoformat()))
    run("INSERT INTO award_notices (award_id, procurement_id, supplier_id, notice_no, award_date, awarded_amount) "
        "VALUES (?, ?, ?, ?, ?, 900000)", (pid, pid, sup, "NOA-" + ref, (TODAY - timedelta(days=5)).isoformat()))

before = q("SELECT COUNT(*), SUM(LENGTH(name)), SUM(supplier_id) FROM suppliers")[0]
pub = anon.get("/api/public/procurements").get_json()["procurements"]
check("public registry publishes the 4 awarded records", len(pub) == 4, [p["id"] for p in pub])
check("public records never carry a supplier id", all("awardee_id" not in p and "awardeeId" not in p for p in pub), pub[0])

lst = sec.get("/api/suppliers").get_json()
rows = {x["id"]: x for x in lst["suppliers"]}
check("staff list shows every registered record once (6 rows)", len(lst["suppliers"]) == 6 and len(rows) == 6)
sm = lst.get("summary", {})
check("summary: 6 records, 5 distinct businesses", sm.get("records") == 6 and sm.get("distinctBusinesses") == 5, sm)
check("summary: 4 suppliers listed on the Public Portal", sm.get("listedOnPublicPortal") == 4, sm)
check("each supplier's public-award count matches what the public registry publishes",
      {i: rows[i].get("publicAwards") for i in rows} == {1: 1, 2: 1, 3: 1, 4: 0, 5: 1, 6: 0},
      {i: rows[i].get("publicAwards") for i in rows})
pub_names = sorted(p["awardee"] for p in pub)
check("the suppliers the staff tab says are public are exactly the public awardees",
      sorted(rows[i]["name"] for i in rows if rows[i].get("publicAwards")) == pub_names, pub_names)
check("the same business in two sources is flagged, not merged",
      [t["id"] for t in rows[1].get("sameBusinessAs", [])] == [5] and not rows[1].get("duplicateInSource")
      and [t["id"] for t in rows[5].get("sameBusinessAs", [])] == [1] and not rows[5].get("duplicateInSource"), rows[1])
mem_list = mem.get("/api/suppliers").get_json()
check("a BAC Member sees the same summary and public counts (TIN masking unchanged)",
      mem_list.get("summary") == sm and {x["id"]: x.get("publicAwards") for x in mem_list["suppliers"]}
      == {i: rows[i].get("publicAwards") for i in rows})
check("an anonymous visitor cannot read the staff list (401/403)", anon.get("/api/suppliers").status_code in (401, 403))

# --- no second record is created for the same business inside one source ----------------------------------------
REF = "SR-2026-002"      # encoded, Pre-Procurement
r = sec.post(f"/api/procurements/{REF}/notice", json={"noticeType": "ITB", "philgepsRef": "9", "publishedDate": (TODAY - timedelta(days=30)).isoformat(),
                                                    "deadline": (TODAY + timedelta(days=5)).isoformat()}, headers=H)
check("(setup) notice posted", r.status_code == 200, r.get_json())
r = sec.post(f"/api/procurements/{REF}/bids", json={"bids": [{"supplier": "ZETA TRADING", "amount": 400000},
                                                         {"supplier": "Astra Builders", "amount": 410000}]}, headers=H)
check("(setup) bids recorded", r.status_code == 200, r.get_json())
check("a bid by a business whose old row has an empty match_key links to that row (no second 'Zeta Trading')",
      q("SELECT COUNT(*) FROM suppliers WHERE data_source='encoded' AND match_key IS NOT 'astra builders' "
        "AND LOWER(name) LIKE 'zeta trading%'")[0][0] == 1, q("SELECT supplier_id, name, match_key FROM suppliers"))
check("a bid for 'Astra Builders' in the City source links to the registered City copy (no third Astra)",
      q("SELECT COUNT(*) FROM suppliers WHERE match_key='astra builders'")[0][0] == 2)
r = sec.post("/api/suppliers", headers=H, json={"name": "zeta trading inc", "address": "1 Rizal St", "city": "Santa Rosa",
                                                 "province": "Laguna", "tin": "", "philgepsRegNo": "", "representatives": []})
check("registering a business that already exists with an empty match_key is refused (400)",
      r.status_code == 400 and "name" in r.get_json().get("errors", {}), (r.status_code, r.get_json()))
r = sec.post("/api/suppliers", headers=H, json={"name": "Golf Engineering", "address": "1 Rizal St", "city": "Santa Rosa",
                                                 "province": "Laguna", "tin": "", "philgepsRegNo": "", "representatives": []})
check("a new City record may share a name with a sample record (sources stay separate)", r.status_code == 201, r.get_json())
lst2 = sec.get("/api/suppliers").get_json()
g_rows = [x for x in lst2["suppliers"] if x["name"] == "Golf Engineering"]
check("...and both Golf Engineering records are flagged as cross-source twins", len(g_rows) == 2
      and all(any(t["dataSource"] != x["dataSource"] for t in x["sameBusinessAs"]) for x in g_rows), g_rows)
check("listing again changes nothing: every earlier supplier row is intact",
      q("SELECT COUNT(*) FROM suppliers WHERE supplier_id <= 6")[0][0] == 6
      and q("SELECT name, match_key, data_source FROM suppliers WHERE supplier_id=6")[0] == ("Zeta Trading", None, ENC))
check("no supplier was deleted by any step", q("SELECT COUNT(*) FROM suppliers")[0][0] >= before[0])

print(f"\nTOTAL: {sum(RESULTS)}/{len(RESULTS)} passed  (SIMULATED - SQLite stand-in for MariaDB)")
sys.exit(0 if all(RESULTS) else 1)
