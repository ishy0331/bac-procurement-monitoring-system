"""
backend/reset_admin_password.py - Emergency password reset for a Super Admin (run on the server computer).

Why: the normal reset is done BY a Super Admin (User Accounts / Password Resets pages). If the only
Super Admin forgets the password, or the account may be compromised, nobody inside the system can
reset it. This script is the offline way: it needs access to the computer that runs the system and to
backend/config.py, so a person on the internet cannot use it.

    python backend\\reset_admin_password.py <username>

What it does (same rules as the Password Resets page):
  * makes a one-time 14-character temporary password and prints it ONCE (only the hash is stored)
  * sets the account to 'Pending activation' (the user must choose a new password at the next sign-in)
  * clears any lock and the failed-attempt count
  * writes one row to the activity log
Existing sessions of that account end at once (the password fingerprint changes).
It only works on accounts whose role is Super Admin. Other users are reset by a Super Admin in the system.
"""
import sys

from werkzeug.security import generate_password_hash

from auth import make_temporary_password
from db import get_db_connection

RESET_ISSUED_ACTION = "Temporary password issued"


def main():
    if len(sys.argv) != 2 or not sys.argv[1].strip():
        sys.exit("Usage: python backend\\reset_admin_password.py <super-admin-username>")
    username = sys.argv[1].strip()

    conn = get_db_connection()
    try:
        conn.autocommit = False
        cur = conn.cursor(dictionary=True, buffered=True)
        cur.execute("SELECT user_id, username, role, status FROM users WHERE username = %s FOR UPDATE", (username,))
        row = cur.fetchone()
        if row is None or row["role"] != "admin":
            conn.rollback()
            sys.exit("No Super Admin account with that username. (Other users are reset by a Super Admin in the system.)")
        temp_password = make_temporary_password()
        cur.execute("UPDATE users SET password_hash = %s, status = 'Pending activation', "
                    "failed_login_count = 0, locked_until = NULL WHERE user_id = %s",
                    (generate_password_hash(temp_password, method="scrypt"), row["user_id"]))
        cur.execute("INSERT INTO activity_log (user_id, actor_label, action, detail, tone, entity_type, entity_id) "
                    "VALUES (%s, %s, %s, %s, 'warn', 'user', %s)",
                    (row["user_id"], "Server console (reset_admin_password.py)", RESET_ISSUED_ACTION,
                     f"Temporary password issued for Super Admin {row['username']} from the server console.",
                     row["user_id"]))
        conn.commit()
    except SystemExit:
        raise
    except Exception as exc:
        conn.rollback()
        sys.exit(f"Nothing was changed. Error: {type(exc).__name__}: {exc}")
    finally:
        conn.close()

    print(f"\nTemporary password for {username}:  {temp_password}")
    print("Shown only once. Sign in with it; you will be asked to choose a new password.\n")


if __name__ == "__main__":
    main()
