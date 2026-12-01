"""
backend/migrate_round5.py - ONE-TIME schema additions for the manuscript features added on 2026-12-01.

    python backend\\migrate_round5.py

Adds (each step is skipped if it is already done, so it is safe to run again):
  1. table annual_procurement_plan   Annual Procurement Plan (APP) lines and their approval
  2. table implementation_docs       Notice to Proceed (works, consulting) or Purchase Order (goods) per procurement
  3. suppliers.tin                   widened to hold an encrypted value
  4. users.email                     widened to hold an encrypted value; new column users.email_hash (keyed hash)
  5. system_settings                 require_approved_app = 0 (off until the Super Admin switches it on)
  6. ENCRYPT EXISTING DATA           only if a field-encryption key is configured (BAC_FIELD_KEY): encrypts the TINs
                                     and e-mails already in the database. Create a key first with
                                     python backend\\field_crypto.py genkey   and keep a copy of it OFF the server.

BACK UP THE DATABASE FIRST (Super Admin -> Backup, or backup.py). It asks for a MariaDB account that may create and
alter tables (normally root). The password is typed at the prompt and never stored or printed.
Existing rows are only changed by step 6, and only to encrypt the TIN and e-mail values.
"""

import getpass
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import mysql.connector                     # noqa: E402

import field_crypto                        # noqa: E402
from config import DB_CONFIG               # noqa: E402

EXPECTED_DATABASE = "procurement_db_frontend_test"

APP_DDL = """
CREATE TABLE IF NOT EXISTS annual_procurement_plan (
    app_id            INT UNSIGNED NOT NULL AUTO_INCREMENT,
    fiscal_year       SMALLINT UNSIGNED NOT NULL,
    pap_code          VARCHAR(40)   NOT NULL COMMENT 'Procurement Project code (PAP) shown in the PMR',
    title             VARCHAR(500)  NOT NULL,
    end_user_unit     VARCHAR(150)  NOT NULL,
    procurement_class VARCHAR(30)   NOT NULL,
    mode_id           {mode_type}   NOT NULL,
    abc               DECIMAL(15,2) NOT NULL,
    fund_source       VARCHAR(80)   NOT NULL DEFAULT 'General Fund',
    budget_class      VARCHAR(4)    NOT NULL DEFAULT 'MOOE' COMMENT 'MOOE or CO',
    early_procurement TINYINT(1)    NOT NULL DEFAULT 0,
    sched_posting     CHAR(7)       NULL COMMENT 'planned month of advertisement/posting, YYYY-MM',
    sched_award       CHAR(7)       NULL COMMENT 'planned month of notice of award, YYYY-MM',
    sched_contract    CHAR(7)       NULL COMMENT 'planned month of contract signing, YYYY-MM',
    status            VARCHAR(12)   NOT NULL DEFAULT 'Draft' COMMENT 'Draft, Submitted, Approved, Rejected, Cancelled',
    remarks           VARCHAR(255)  NULL,
    submitted_at      DATETIME      NULL,
    decided_by        {user_type}   NULL,
    decided_at        DATETIME      NULL,
    decision_remarks  VARCHAR(255)  NULL,
    procurement_id    {proc_type}   NULL COMMENT 'set when a procurement is started from this approved line',
    created_by        {user_type}   NULL,
    created_at        DATETIME      NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_by        {user_type}   NULL,
    updated_at        DATETIME      NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (app_id),
    UNIQUE KEY uq_app_year_code (fiscal_year, pap_code),
    UNIQUE KEY uq_app_procurement (procurement_id),
    KEY idx_app_status (fiscal_year, status),
    CONSTRAINT fk_app_mode FOREIGN KEY (mode_id) REFERENCES procurement_modes (mode_id)
        ON DELETE RESTRICT ON UPDATE CASCADE,
    CONSTRAINT fk_app_procurement FOREIGN KEY (procurement_id) REFERENCES procurements (procurement_id)
        ON DELETE SET NULL ON UPDATE CASCADE,
    CONSTRAINT fk_app_decided_by FOREIGN KEY (decided_by) REFERENCES users (user_id)
        ON DELETE SET NULL ON UPDATE CASCADE,
    CONSTRAINT fk_app_created_by FOREIGN KEY (created_by) REFERENCES users (user_id)
        ON DELETE SET NULL ON UPDATE CASCADE,
    CONSTRAINT fk_app_updated_by FOREIGN KEY (updated_by) REFERENCES users (user_id)
        ON DELETE SET NULL ON UPDATE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
  COMMENT='Annual Procurement Plan lines (RA 9184 IRR Sec. 7) and their approval'
"""

IMPL_DDL = """
CREATE TABLE IF NOT EXISTS implementation_docs (
    impl_id         INT UNSIGNED NOT NULL AUTO_INCREMENT,
    procurement_id  {proc_type} NOT NULL,
    doc_type        VARCHAR(3)   NOT NULL COMMENT 'NTP (works, consulting) or PO (goods)',
    doc_no          VARCHAR(50)  NOT NULL,
    doc_date        DATE         NOT NULL,
    delivery_date   DATE         NULL COMMENT 'delivery / completion',
    accepted_date   DATE         NULL COMMENT 'inspection and acceptance',
    issued_by       {user_type}  NULL,
    created_at      DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at      DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (impl_id),
    UNIQUE KEY uq_impl_procurement (procurement_id),
    UNIQUE KEY uq_impl_doc_no (doc_no),
    CONSTRAINT fk_impl_procurement FOREIGN KEY (procurement_id) REFERENCES procurements (procurement_id)
        ON DELETE RESTRICT ON UPDATE CASCADE,
    CONSTRAINT fk_impl_issued_by FOREIGN KEY (issued_by) REFERENCES users (user_id)
        ON DELETE SET NULL ON UPDATE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
  COMMENT='Notice to Proceed / Purchase Order, delivery and acceptance dates'
"""


def _text(value):
    return value.decode() if isinstance(value, (bytes, bytearray)) else str(value)


def column_info(cur, table, column):
    cur.execute("SELECT COLUMN_TYPE, IS_NULLABLE, CHARACTER_MAXIMUM_LENGTH FROM information_schema.COLUMNS "
                "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s AND COLUMN_NAME = %s", (table, column))
    row = cur.fetchone()
    if row is None:
        return None
    return {"type": _text(row[0]).upper(), "nullable": _text(row[1]) == "YES", "length": row[2]}


def need_column(cur, table, column):
    info = column_info(cur, table, column)
    if info is None:
        sys.exit(f"Stopped: {table}.{column} was not found. Is this the right database?")
    return info


def table_exists(cur, name):
    cur.execute("SELECT COUNT(*) FROM information_schema.TABLES WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s",
                (name,))
    return bool(cur.fetchone()[0])


def widen(cur, table, column, new_len, note):
    info = need_column(cur, table, column)
    if info["length"] and int(info["length"]) >= new_len:
        print(f"  {table}.{column}: already wide enough ({info['length']}).")
        return
    null = "NULL" if info["nullable"] else "NOT NULL"
    cur.execute(f"ALTER TABLE {table} MODIFY COLUMN {column} VARCHAR({new_len}) {null}")
    print(f"  {table}.{column}: widened to VARCHAR({new_len}) ({note}).")


def main():
    print("Round 5 schema: APP, Notice to Proceed / Purchase Order, encrypted personal data\n")
    print(f"Database: {DB_CONFIG.get('database')} on {DB_CONFIG.get('host')}:{DB_CONFIG.get('port')}")
    print("Back up the database first. Press Ctrl+C now to stop.\n")
    user = input("MariaDB account that may create/alter tables [root]: ").strip() or "root"
    password = getpass.getpass(f"Password for {user}: ")
    try:
        conn = mysql.connector.connect(**dict(DB_CONFIG, user=user, password=password))
    except Exception as exc:
        sys.exit(f"Could not connect: {type(exc).__name__}. Check the account and password.")
    try:
        cur = conn.cursor()
        cur.execute("SELECT DATABASE()")
        database = cur.fetchone()[0]
        if database != EXPECTED_DATABASE:
            sys.exit(f"Stopped: connected to '{database}', expected '{EXPECTED_DATABASE}'. Nothing was changed.")
        types = dict(proc_type=need_column(cur, "procurements", "procurement_id")["type"],
                     user_type=need_column(cur, "users", "user_id")["type"],
                     mode_type=need_column(cur, "procurement_modes", "mode_id")["type"])

        print("1. annual_procurement_plan")
        if table_exists(cur, "annual_procurement_plan"):
            print("  already exists.")
        else:
            cur.execute(APP_DDL.format(**types))
            print("  created.")
        print("2. implementation_docs")
        if table_exists(cur, "implementation_docs"):
            print("  already exists.")
        else:
            cur.execute(IMPL_DDL.format(**types))
            print("  created.")
        print("3. suppliers.tin")
        widen(cur, "suppliers", "tin", 255, "room for the encrypted value")
        print("4. users.email / users.email_hash")
        widen(cur, "users", "email", 512, "room for the encrypted value")
        if column_info(cur, "users", "email_hash") is None:
            cur.execute("ALTER TABLE users ADD COLUMN email_hash CHAR(64) NULL, "
                        "ADD UNIQUE KEY uq_users_email_hash (email_hash)")
            print("  users.email_hash: added.")
        else:
            print("  users.email_hash: already there.")
        print("5. system_settings")
        cur.execute("INSERT IGNORE INTO system_settings (setting_key, setting_value) VALUES ('require_approved_app', '0')")
        print("  require_approved_app = 0 (a procurement may be started without an approved APP line; "
              "Super Admin can switch this on).")
        conn.commit()

        print("6. encrypt existing personal data")
        if not field_crypto.enabled():
            print("  No key configured (BAC_FIELD_KEY), so encryption is OFF and nothing was encrypted.\n"
                  "  To switch it on: python backend\\field_crypto.py genkey -> set BAC_FIELD_KEY -> run this script again.")
        else:
            done_tin = done_mail = 0
            cur.execute("SELECT supplier_id, tin FROM suppliers WHERE tin IS NOT NULL AND tin <> '' "
                        "AND tin NOT LIKE 'enc:v1:%'")
            for supplier_id, tin in cur.fetchall():
                cur.execute("UPDATE suppliers SET tin = %s WHERE supplier_id = %s",
                            (field_crypto.encrypt(tin), supplier_id))
                done_tin += 1
            cur.execute("SELECT user_id, email FROM users WHERE email IS NOT NULL AND email <> ''")
            for user_id, email in cur.fetchall():
                plain = field_crypto.decrypt(_text(email)) if str(email).startswith(field_crypto.PREFIX) else _text(email)
                cur.execute("UPDATE users SET email = %s, email_hash = %s WHERE user_id = %s",
                            (field_crypto.encrypt(plain), field_crypto.blind_index(plain), user_id))
                done_mail += 1
            conn.commit()
            print(f"  encrypted {done_tin} TIN value(s); {done_mail} e-mail address(es) encrypted/indexed.")
            print("  KEEP A COPY OF THE KEY OFF THE SERVER. Without it these fields cannot be read.")
        print("\nDone. Restart the server.")
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
