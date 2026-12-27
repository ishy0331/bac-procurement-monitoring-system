"""
backend/migrate_goods_ntp.py - ONE-TIME schema addition: Notice to Proceed for goods.

Works and consulting projects already have their Notice to Proceed in implementation_docs. A goods project keeps its
Purchase Order there, so its Notice to Proceed needs a place of its own: the table goods_notices_to_proceed.

    python backend/migrate_goods_ntp.py

BACK UP THE DATABASE FIRST. It asks for a MariaDB account that may create tables (normally root); the password is typed
at the prompt and never stored or printed. Host, port and database come from DB_CONFIG in backend/config.py.
Safe to run again: if the table exists, nothing is changed. Existing tables and rows are not touched.
"""

import getpass
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import mysql.connector                     # noqa: E402

from config import DB_CONFIG               # noqa: E402
from migrate_documents import EXPECTED_DATABASE, column_type    # noqa: E402

TABLE = "goods_notices_to_proceed"
DDL = """
CREATE TABLE goods_notices_to_proceed (
    procurement_id  {proc_type} NOT NULL,
    ntp_no          VARCHAR(50)  NOT NULL,
    ntp_date        DATE         NOT NULL,
    recorded_by     {user_type}  NULL,
    created_at      DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (procurement_id),
    UNIQUE KEY uq_goods_ntp_no (ntp_no),
    CONSTRAINT fk_goods_ntp_procurement FOREIGN KEY (procurement_id)
        REFERENCES procurements (procurement_id) ON DELETE RESTRICT ON UPDATE CASCADE,
    CONSTRAINT fk_goods_ntp_recorded_by FOREIGN KEY (recorded_by)
        REFERENCES users (user_id) ON DELETE SET NULL ON UPDATE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
  COMMENT='Notice to Proceed of goods projects (works and consulting: implementation_docs)'
"""


def main():
    print(f"Notice to Proceed for goods: create table {TABLE}\n")
    print(f"Database: {DB_CONFIG.get('database')} on {DB_CONFIG.get('host')}:{DB_CONFIG.get('port')}")
    user = input("MariaDB account that may create tables [root]: ").strip() or "root"
    password = getpass.getpass(f"Password for {user}: ")
    try:
        conn = mysql.connector.connect(**dict(DB_CONFIG, user=user, password=password))
    except Exception as exc:
        sys.exit(f"Could not connect: {type(exc).__name__}. Check the account and password. Nothing was changed.")
    try:
        cur = conn.cursor()
        cur.execute("SELECT DATABASE()")
        database = cur.fetchone()[0]
        if database != EXPECTED_DATABASE:
            sys.exit(f"Stopped: connected to '{database}', expected '{EXPECTED_DATABASE}'. Nothing was changed.")
        cur.execute("SELECT COUNT(*) FROM information_schema.TABLES WHERE TABLE_SCHEMA = DATABASE() "
                    "AND TABLE_NAME = %s", (TABLE,))
        if cur.fetchone()[0]:
            print(f"The table {TABLE} already exists. Nothing was changed.")
            return 0
        cur.execute(DDL.format(proc_type=column_type(cur, "procurements", "procurement_id"),
                               user_type=column_type(cur, "users", "user_id")))
        print(f"Created {TABLE}. Restart the server.")
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
