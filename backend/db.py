import logging

import mysql.connector

from clock import now_local
from config import DB_CONFIG


def _utc_offset():
    """The City time zone's offset from UTC as '+08:00' (see clock.py / TIMEZONE in config.py)."""
    seconds = int(now_local().utcoffset().total_seconds())
    sign = "+" if seconds >= 0 else "-"
    hours, minutes = divmod(abs(seconds) // 60, 60)
    return f"{sign}{hours:02d}:{minutes:02d}"


def get_db_connection():
    conn = mysql.connector.connect(**DB_CONFIG)
    # NOW() and TIMESTAMP defaults then use City time on every server (the Azure VM runs on UTC), so the activity
    # log, upload times and archive times match the clock the people in the office see.
    try:
        cur = conn.cursor()
        cur.execute("SET time_zone = %s", (_utc_offset(),))
        cur.close()
    except Exception:
        logging.getLogger(__name__).warning("Could not set the database session time zone", exc_info=True)
    return conn
