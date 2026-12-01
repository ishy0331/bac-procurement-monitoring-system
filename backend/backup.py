"""
backend/backup.py - make a backup from the command line (for a scheduled task on the server).

    python backend\\backup.py

Same result as Super Admin -> Backup -> "Back up now": a dated .zip in BACKUP_DIR (database + uploaded files), checked,
old ones pruned. Uses the normal app account from backend/config.py. Exit code 0 = OK, 1 = failed.

Schedule it (Linux VM):   0 2 * * *  cd ~/bac && .venv/bin/python backend/backup.py
Schedule it (Windows):    schtasks /Create /SC DAILY /ST 02:00 /TN "BAC backup" /TR "C:\\path\\.venv\\Scripts\\python.exe C:\\path\\backend\\backup.py"
Then copy the newest zip OFF the server regularly.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import backup_service            # noqa: E402
from db import get_db_connection  # noqa: E402


def main():
    conn = get_db_connection()
    try:
        manifest = backup_service.create_backup(conn, actor="backup.py")
    except backup_service.BackupError as exc:
        print("Backup FAILED:", exc)
        return 1
    finally:
        conn.close()
    print(f"Backup OK: {backup_service.BACKUP_DIR / manifest['name']}  ({manifest['bytes']:,} bytes, "
          f"{len(manifest['tables'])} tables, {len(manifest['uploads'])} uploaded files)")
    if not manifest["piiEncryptionOn"]:
        print("Note: personal data encryption is OFF; the TINs and e-mails inside are plain text.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
