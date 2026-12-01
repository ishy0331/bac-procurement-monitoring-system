"""
backend/backup_service.py - backup of the database and the uploaded files (no external tools needed).

create_backup() writes ONE dated .zip into BACKUP_DIR (config.py; default <project>/backups):

    database.sql     every table (structure + rows) and view, as plain SQL. Made with a consistent snapshot, so the
                     tables match each other even while people are working. Written by this program with the normal
                     app account (it only needs SELECT), so mysqldump is not required.
    uploads/...      every file in UPLOAD_DIR (the procurement documents)
    manifest.json    when, by whom, tables with row counts, files with SHA-256, and whether personal data is encrypted
    RESTORE.txt      how to put it back

IMPORTANT - what a backup contains
  * It contains password hashes and personal data. Keep the zip as safe as the server. If PII encryption is ON, the TINs
    and e-mails inside are encrypted, and the KEY (BAC_FIELD_KEY) is NOT in the backup: keep a copy of the key somewhere
    else, or the encrypted fields cannot be read after a restore.
  * Keep copies OFF the server (another computer, cloud storage) - a backup on the same VM does not survive losing the VM.

Retention: the newest BACKUP_KEEP (default 14) backups are kept; older ones are deleted when a new one is made.
"""

import datetime as _dt
import hashlib
import json
import os
import re
import tempfile
import threading
import zipfile
from decimal import Decimal
from pathlib import Path

import config
import field_crypto
from clock import now_local

BACKEND_DIR = Path(__file__).resolve().parent
PROJECT_DIR = BACKEND_DIR.parent
BACKUP_DIR = Path(getattr(config, "BACKUP_DIR", PROJECT_DIR / "backups"))
UPLOAD_DIR = Path(getattr(config, "UPLOAD_DIR", PROJECT_DIR / "uploads"))
BACKUP_KEEP = max(1, int(getattr(config, "BACKUP_KEEP", 14)))
NAME_PATTERN = re.compile(r"^bac-backup-\d{8}-\d{6}\.zip$")
ROWS_PER_INSERT = 200

_lock = threading.Lock()


class BackupError(Exception):
    pass


class BackupBusy(BackupError):
    pass


# ---------------------------------------------------------------------------
# SQL text
# ---------------------------------------------------------------------------
_ESCAPES = {"\\": "\\\\", "'": "\\'", "\0": "\\0", "\n": "\\n", "\r": "\\r", "\x1a": "\\Z"}


def sql_literal(value):
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, (int, Decimal)):
        return str(value)
    if isinstance(value, float):
        return repr(value)
    if isinstance(value, (bytes, bytearray)):
        return "0x" + bytes(value).hex() if value else "''"
    if isinstance(value, (_dt.datetime, _dt.date, _dt.time, _dt.timedelta)):
        value = str(value)
    text = str(value)
    return "'" + "".join(_ESCAPES.get(ch, ch) for ch in text) + "'"


def _q(name):
    return "`" + str(name).replace("`", "``") + "`"


def _text(value):
    return value.decode("utf-8") if isinstance(value, (bytes, bytearray)) else str(value)


def dump_database(conn, out):
    """Write the whole database as SQL to the text file object `out`. Returns {table: row_count}."""
    cur = conn.cursor()
    try:
        cur.execute("SET SESSION TRANSACTION ISOLATION LEVEL REPEATABLE READ")
    except Exception:
        pass
    try:
        cur.execute("START TRANSACTION WITH CONSISTENT SNAPSHOT")
    except Exception:
        pass
    cur.execute("SHOW FULL TABLES")
    objects = [(_text(r[0]), _text(r[1]).upper()) for r in cur.fetchall()]
    tables = [n for n, kind in objects if kind == "BASE TABLE"]
    views = [n for n, kind in objects if kind == "VIEW"]
    out.write("-- BAC Procurement Monitoring System: database backup\n")
    out.write(f"-- Created {now_local().strftime('%Y-%m-%d %H:%M:%S')} (Asia/Manila)\n")
    out.write("SET NAMES utf8mb4;\nSET FOREIGN_KEY_CHECKS=0;\nSET UNIQUE_CHECKS=0;\n"
              "SET SQL_MODE='NO_AUTO_VALUE_ON_ZERO';\n\n")
    counts = {}
    for table in tables:
        cur.execute(f"SHOW CREATE TABLE {_q(table)}")
        ddl = _text(cur.fetchone()[1])
        out.write(f"-- Table {table}\nDROP TABLE IF EXISTS {_q(table)};\n{ddl};\n")
        cur.execute(f"SELECT * FROM {_q(table)}")
        columns = ", ".join(_q(d[0]) for d in cur.description)
        n = 0
        while True:
            rows = cur.fetchmany(ROWS_PER_INSERT)
            if not rows:
                break
            values = ",\n".join("(" + ", ".join(sql_literal(v) for v in row) + ")" for row in rows)
            out.write(f"INSERT INTO {_q(table)} ({columns}) VALUES\n{values};\n")
            n += len(rows)
        counts[table] = n
        out.write("\n")
    for view in views:
        try:
            cur.execute(f"SHOW CREATE VIEW {_q(view)}")
            row = cur.fetchone()
            out.write(f"-- View {view}\nDROP VIEW IF EXISTS {_q(view)};\n{_text(row[1])};\n\n")
        except Exception:
            out.write(f"-- View {view}: structure could not be read with this account (SHOW VIEW privilege); "
                      "re-create it from the original schema script.\n\n")
    out.write("SET FOREIGN_KEY_CHECKS=1;\nSET UNIQUE_CHECKS=1;\n")
    try:
        conn.rollback()                    # end the read-only snapshot
    except Exception:
        pass
    return counts


# ---------------------------------------------------------------------------
# Zip
# ---------------------------------------------------------------------------
RESTORE_TEXT = """HOW TO RESTORE THIS BACKUP  (do this on a test copy first)

1. Stop the BAC system (stop the server / containers).
2. Database: as the MariaDB root user, on the SAME database name the system uses:
       mysql -u root -p procurement_db_frontend_test < database.sql
   (It drops and re-creates every table in the file, then loads the rows.)
3. Uploaded documents: copy the folder  uploads\\  from this zip back into the system's uploads folder
   (UPLOAD_DIR in backend/config.py; default <project>\\uploads).
4. If personal data encryption was ON: set the SAME BAC_FIELD_KEY as before. It is not in this backup.
   A different key leaves the TINs and e-mails unreadable.
5. Start the system and check: sign in, open the dashboard, open a procurement, download a document.
   The knowledge graph (Neo4j) is rebuilt from the database: Super Admin -> Graph maintenance -> Verify / sync.

Keep this file and the zip somewhere safe: the zip holds password hashes and personal data.
"""


def _sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _stamp_name():
    return "bac-backup-" + now_local().strftime("%Y%m%d-%H%M%S") + ".zip"


def create_backup(conn, actor="system"):
    """Make one backup zip and return its manifest (plus name, size, sha256). Raises BackupBusy if another backup
    is running, BackupError on any failure (nothing half-written is left behind)."""
    if not _lock.acquire(blocking=False):
        raise BackupBusy("A backup is already running. Try again in a minute.")
    tmp_sql = tmp_zip = None
    try:
        BACKUP_DIR.mkdir(parents=True, exist_ok=True)
        fd, tmp_sql = tempfile.mkstemp(prefix="bac-dump-", suffix=".sql", dir=BACKUP_DIR)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as out:
            counts = dump_database(conn, out)
        uploads = []
        if UPLOAD_DIR.is_dir():
            for p in sorted(UPLOAD_DIR.iterdir()):
                if p.is_file():
                    uploads.append({"name": p.name, "bytes": p.stat().st_size, "sha256": _sha256(p)})
        manifest = {"created": now_local().isoformat(timespec="seconds"), "createdBy": actor,
                    "tables": counts, "uploads": uploads, "piiEncryptionOn": field_crypto.enabled(),
                    "note": "The encryption key (BAC_FIELD_KEY) is NOT part of this backup."}
        name = _stamp_name()
        final = BACKUP_DIR / name
        if final.exists():
            raise BackupError("A backup with this timestamp already exists. Wait a second and try again.")
        fd, tmp_zip = tempfile.mkstemp(prefix="bac-zip-", suffix=".tmp", dir=BACKUP_DIR)
        os.close(fd)
        with zipfile.ZipFile(tmp_zip, "w", zipfile.ZIP_DEFLATED) as z:
            z.write(tmp_sql, "database.sql")
            for u in uploads:
                z.write(UPLOAD_DIR / u["name"], "uploads/" + u["name"])
            z.writestr("manifest.json", json.dumps(manifest, indent=2))
            z.writestr("RESTORE.txt", RESTORE_TEXT)
        problems = verify_zip(tmp_zip)
        if problems:
            raise BackupError("The new backup failed its own check: " + "; ".join(problems))
        os.replace(tmp_zip, final)
        tmp_zip = None
        try:
            os.chmod(final, 0o600)
        except OSError:
            pass
        _prune()
        manifest.update(name=name, bytes=final.stat().st_size, sha256=_sha256(final))
        return manifest
    except BackupError:
        raise
    except Exception as exc:
        raise BackupError(f"The backup could not be made ({type(exc).__name__}).") from exc
    finally:
        for p in (tmp_sql, tmp_zip):
            if p and os.path.exists(p):
                try:
                    os.remove(p)
                except OSError:
                    pass
        _lock.release()


def verify_zip(path):
    """Re-read a backup and return a list of problems (empty = fine)."""
    problems = []
    try:
        with zipfile.ZipFile(path) as z:
            bad = z.testzip()
            if bad:
                problems.append(f"damaged file inside the zip: {bad}")
            names = set(z.namelist())
            for need in ("database.sql", "manifest.json"):
                if need not in names:
                    problems.append(f"{need} is missing")
            if problems:
                return problems
            manifest = json.loads(z.read("manifest.json"))
            sql = z.read("database.sql").decode("utf-8", "replace")
            for table in manifest.get("tables", {}):
                if f"CREATE TABLE `{table}`" not in sql and f'CREATE TABLE "{table}"' not in sql \
                        and f"CREATE TABLE {table}" not in sql:
                    problems.append(f"table {table} is missing from database.sql")
            for u in manifest.get("uploads", []):
                member = "uploads/" + u["name"]
                if member not in names:
                    problems.append(f"upload {u['name']} is missing")
                elif hashlib.sha256(z.read(member)).hexdigest() != u["sha256"]:
                    problems.append(f"upload {u['name']} does not match its checksum")
    except zipfile.BadZipFile:
        problems.append("not a valid zip file")
    except Exception as exc:
        problems.append(f"could not be checked ({type(exc).__name__})")
    return problems


def list_backups():
    if not BACKUP_DIR.is_dir():
        return []
    out = []
    for p in sorted(BACKUP_DIR.iterdir(), reverse=True):
        if p.is_file() and NAME_PATTERN.match(p.name):
            st = p.stat()
            out.append({"name": p.name, "bytes": st.st_size,
                        "created": _dt.datetime.strptime(p.name[11:26], "%Y%m%d-%H%M%S").strftime("%Y-%m-%d %H:%M:%S")})
    return out


def backup_path(name):
    """Path of a backup by NAME, or None. Only names made by this program are accepted (no path tricks)."""
    if not isinstance(name, str) or not NAME_PATTERN.match(name):
        return None
    p = BACKUP_DIR / name
    return p if p.is_file() else None


def _prune():
    files = [b["name"] for b in list_backups()]          # newest first
    for name in files[BACKUP_KEEP:]:
        try:
            (BACKUP_DIR / name).unlink()
        except OSError:
            pass
