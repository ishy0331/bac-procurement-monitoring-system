"""
backend/backup_api.py - Super Admin: back up the database and uploads, download the backups, see the security status.

    GET  /api/admin/backups                   list of backups + where they are kept + PII-encryption status
    POST /api/admin/backups                   make a backup now (database + uploaded documents)
    GET  /api/admin/backups/<name>            download one backup (.zip)
    GET  /api/admin/backups/<name>/verify     re-check a stored backup (zip integrity, tables, file checksums)

Restoring is deliberately NOT a button: it replaces the live data. The steps are inside every backup (RESTORE.txt)
and in README.md. Every backup, download and check is written to the activity log.
"""

from flask import Blueprint, current_app, g, jsonify, send_file

import backup_service
import field_crypto
from auth import require_role
from db import get_db_connection
from procurement_api import json_error, log_activity, run_write

backup_bp = Blueprint("backup", __name__)


def _audit(action, detail, tone="info"):
    try:
        run_write(lambda cur: log_activity(cur, action, detail, entity_type="backup", tone=tone))
    except Exception:
        current_app.logger.exception("Could not write the backup audit row")


def _pii_status():
    """Is encryption on, and how many stored values are still plain text (needs migrate_round5.py)?"""
    status = {"enabled": field_crypto.enabled(), "plainTins": None, "plainEmails": None}
    if not status["enabled"]:
        return status
    conn = None
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute("SELECT COUNT(*) FROM suppliers WHERE tin IS NOT NULL AND tin <> '' AND tin NOT LIKE 'enc:v1:%'")
        status["plainTins"] = int(cur.fetchone()[0])
        cur.execute("SELECT COUNT(*) FROM users WHERE email IS NOT NULL AND email <> '' AND email NOT LIKE 'enc:v1:%'")
        status["plainEmails"] = int(cur.fetchone()[0])
    except Exception:
        current_app.logger.exception("PII status check failed")
    finally:
        if conn is not None:
            conn.close()
    return status


@backup_bp.route("/api/admin/backups", methods=["GET"])
@require_role("admin")
def list_backups():
    resp = jsonify({"status": "success", "backups": backup_service.list_backups(),
                    "folder": str(backup_service.BACKUP_DIR), "keep": backup_service.BACKUP_KEEP,
                    "pii": _pii_status()})
    resp.headers["Cache-Control"] = "no-store"
    return resp


@backup_bp.route("/api/admin/backups", methods=["POST"])
@require_role("admin")
def make_backup():
    conn = None
    try:
        conn = get_db_connection()
        manifest = backup_service.create_backup(conn, actor=g.user["username"])
    except backup_service.BackupBusy as exc:
        return json_error(str(exc), 409, code="busy")
    except backup_service.BackupError as exc:
        current_app.logger.exception("Backup failed")
        _audit("Backup failed", str(exc), "warn")
        return json_error(str(exc), 500)
    finally:
        if conn is not None:
            conn.close()
    tables = sum(manifest["tables"].values())
    _audit("Backup created", f"{manifest['name']} - {len(manifest['tables'])} tables, {tables} rows, "
           f"{len(manifest['uploads'])} uploaded files, {manifest['bytes']:,} bytes.", "ok")
    return jsonify({"status": "success", "message": f"Backup {manifest['name']} created and checked.",
                    "backup": {"name": manifest["name"], "bytes": manifest["bytes"], "sha256": manifest["sha256"],
                               "tables": len(manifest["tables"]), "rows": tables,
                               "uploads": len(manifest["uploads"])},
                    "backups": backup_service.list_backups()}), 201


@backup_bp.route("/api/admin/backups/<name>", methods=["GET"])
@require_role("admin")
def download_backup(name):
    path = backup_service.backup_path(name)
    if path is None:
        return json_error("Backup not found.", 404)
    _audit("Backup downloaded", f"{name} downloaded by {g.user['username']}.", "info")
    resp = send_file(path, mimetype="application/zip", as_attachment=True, download_name=name)
    resp.headers["Cache-Control"] = "no-store"
    return resp


@backup_bp.route("/api/admin/backups/<name>/verify", methods=["GET"])
@require_role("admin")
def verify_backup(name):
    path = backup_service.backup_path(name)
    if path is None:
        return json_error("Backup not found.", 404)
    problems = backup_service.verify_zip(path)
    _audit("Backup checked", f"{name}: " + ("no problems found." if not problems else "; ".join(problems)),
           "ok" if not problems else "warn")
    return jsonify({"status": "success", "ok": not problems, "problems": problems})
