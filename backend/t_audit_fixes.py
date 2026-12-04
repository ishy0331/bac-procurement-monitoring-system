"""
backend/t_audit_fixes.py - ISOLATED, SIMULATED tests for the fixes from the 2026-12-02 audit.

Run from backend/:   python t_audit_fixes.py

  D. Public documents: a document marked public is shown on the Public Portal only while its procurement is published
     (Posted or Awarded); staff still see and download it at every stage.
  T. One clock: the database session is set to City time, and the login lock / reset cooldown use the same clock even
     when the server itself runs on UTC.

Safety: same stand-in as t_features.py (SQLite instead of MariaDB, real db.py never imported into the app; db.py is
tested separately against a fake mysql.connector).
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

print("=== D. Public documents follow publication ===")
import io
with sqlite3.connect(DB_FILE) as c:
    c.executescript(DOCS_TABLE)


def upload(ref, title, public=True):
    r = sec.post(f"/api/procurements/{ref}/documents", headers=H, content_type="multipart/form-data",
                 data={"docType": "BAC Resolution", "title": title, "isPublic": "1" if public else "0",
                       "file": (io.BytesIO(b"%PDF-1.4 test"), title.replace(" ", "_") + ".pdf")})
    assert r.status_code == 201, r.get_json()
    return r.get_json()["documentId"]


def set_status(pid, status):
    with sqlite3.connect(DB_FILE) as c:
        c.execute("UPDATE procurements SET status=? WHERE procurement_id=?", (status, pid))


def public_titles():
    return sorted(d["title"] for d in anon.get("/api/public/documents").get_json()["documents"])


doc_id = upload("SR-2026-002", "Draft resolution")          # SR-2026-002 is Pre-Procurement
for status, shown in (("Pre-Procurement", False), ("Under Evaluation", False), ("Recommended for Award", False),
                      ("Failed Bidding", False), ("Posted (ITB/RFQ)", True), ("Awarded", True)):
    set_status(101, status)
    check(f"public list {'shows' if shown else 'hides'} a public document while the record is '{status}'",
          (public_titles() == ["Draft resolution"]) == shown, public_titles())
    code = anon.get(f"/api/public/documents/{doc_id}/download").status_code
    check(f"anonymous download is {'allowed' if shown else 'refused (404)'} at '{status}'", code == (200 if shown else 404), code)
    check(f"staff still list and download it at '{status}'",
          any(d["documentId"] == doc_id for d in sec.get("/api/documents").get_json()["documents"])
          and sec.get(f"/api/documents/{doc_id}/download").status_code == 200)
set_status(101, "Under Evaluation")
check("a public-document search on the Public Portal cannot find a hidden record's file",
      anon.get("/api/public/documents?q=Draft").get_json()["documents"] == []
      and anon.get("/api/public/documents?q=SR-2026-002").get_json()["documents"] == [])
check("nothing was deleted or changed: the document is still marked public",
      q("SELECT is_public, deleted_at FROM procurement_documents WHERE document_id=?", (doc_id,))[0] == (1, None))

print("=== T. One clock (City time) ===")
import importlib.util
import time
import auth
import clock as clock_mod


class FakeCur:
    def __init__(self, log): self.log = log
    def execute(self, sql, params=()): self.log.append((sql, params))
    def close(self): pass


class FakeConn:
    def __init__(self, log): self.log = log
    def cursor(self): return FakeCur(self.log)


calls = []
fake_mysql = types.ModuleType("mysql"); fake_connector = types.ModuleType("mysql.connector")
fake_connector.connect = lambda **kw: FakeConn(calls)
fake_mysql.connector = fake_connector
saved = {k: sys.modules.get(k) for k in ("mysql", "mysql.connector", "config")}
sys.modules.update({"mysql": fake_mysql, "mysql.connector": fake_connector})
import config as _cfg
_cfg.DB_CONFIG = {"host": "x"}
spec = importlib.util.spec_from_file_location("db_real", os.path.join(HERE, "db.py"))
db_real = importlib.util.module_from_spec(spec); spec.loader.exec_module(db_real)
db_real.get_db_connection()
check("db.py sets the session time zone to City time (+08:00) on every connection",
      calls == [("SET time_zone = %s", ("+08:00",))], calls)
for k, v in saved.items():
    if v is None: sys.modules.pop(k, None)
    else: sys.modules[k] = v

old_tz = os.environ.get("TZ")
os.environ["TZ"] = "UTC"; time.tzset()
try:
    server_now = datetime.now()
    city_now = auth._db_now()
    check("on a UTC server the login clock is still City time (about 8 hours ahead of the server clock)",
          7.9 * 3600 < (city_now - server_now).total_seconds() < 8.1 * 3600, (server_now, city_now))
    check("auth._db_now() is naive (what MariaDB DATETIME columns hold)", city_now.tzinfo is None)
finally:
    if old_tz is None: os.environ.pop("TZ", None)
    else: os.environ["TZ"] = old_tz
    time.tzset()
# lockout and reset cooldown still behave (they now use that clock)
bad = flask_app.test_client()
codes = [login(bad, "t_member", "wrong-password-xx", "BAC Member").status_code for _ in range(5)]
check("5 wrong passwords lock the account (423 on the 5th)", codes[:4] == [401] * 4 and codes[4] == 423, codes)
check("a locked account stays locked (423) even with the right password",
      login(bad, "t_member", PW["mem"], "BAC Member").status_code == 423)
with sqlite3.connect(DB_FILE) as c:
    lu = c.execute("SELECT locked_until FROM users WHERE username='t_member'").fetchone()[0]
lu = datetime.fromisoformat(str(lu)) if not isinstance(lu, datetime) else lu
check("the stored lock expiry is about 15 minutes ahead on the City clock",
      14 * 60 < (lu - auth._db_now()).total_seconds() <= 15 * 60 + 5, lu)

print(f"\nTOTAL: {sum(RESULTS)}/{len(RESULTS)} passed  (SIMULATED - SQLite stand-in for MariaDB)")
sys.exit(0 if all(RESULTS) else 1)
