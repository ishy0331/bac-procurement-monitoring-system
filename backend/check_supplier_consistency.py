"""
backend/check_supplier_consistency.py - READ-ONLY report on supplier records (nothing is changed).

Run from backend/ on the computer that hosts the database:   python check_supplier_consistency.py

Shows what the Staff "Suppliers" tab and the Public Portal's supplier lookup each list, and why they differ:
  1. suppliers repeated INSIDE one data source (same normalised name), including rows with an empty match_key
  2. the same business present in BOTH 'sample' and 'encoded' (kept apart on purpose, never merged)
  3. which suppliers the Public Portal lists (published awards only) and which staff-only suppliers it does not
Only SELECT statements are run. To remove a repeated record, decide with the BAC which one to keep and do it by hand
(re-point its bids/awards first); this script never deletes or edits anything.
"""
from db import get_db_connection
from procurement_api import normalize_key
from public_registry import published_award_counts


def main():
    conn = get_db_connection()
    try:
        cur = conn.cursor(dictionary=True)
        cur.execute("SELECT s.supplier_id, s.name, s.match_key, s.data_source, "
                    "(SELECT COUNT(*) FROM bids b WHERE b.supplier_id = s.supplier_id) AS bids, "
                    "(SELECT COUNT(*) FROM award_notices a WHERE a.supplier_id = s.supplier_id) AS awards "
                    "FROM suppliers s WHERE s.data_source IN ('sample', 'encoded', 'public') ORDER BY s.name, s.supplier_id")
        rows = cur.fetchall()
        public = published_award_counts(conn)
    finally:
        conn.close()

    groups = {}
    for r in rows:
        groups.setdefault((normalize_key(r["name"]), r["data_source"]), []).append(r)
    cross = {}
    for r in rows:
        cross.setdefault(normalize_key(r["name"]), set()).add(r["data_source"])

    print(f"Staff tab lists {len(rows)} records; {len({normalize_key(r['name']) for r in rows})} distinct business names.")
    print(f"Public Portal lists {len(public)} suppliers (those with a published award).\n")

    print("1. Repeated INSIDE one data source:")
    found = False
    for (key, src), g in groups.items():
        if len(g) > 1:
            found = True
            print(f"   [{src}] {key!r}: " + "; ".join(
                f"#{r['supplier_id']} {r['name']!r} (match_key={r['match_key']!r}, bids={r['bids']}, awards={r['awards']})" for r in g))
    print("   none" if not found else "")

    print("2. Same business in both 'sample' and 'encoded' (separate by design):")
    found = False
    for key, srcs in cross.items():
        if len(srcs) > 1:
            found = True
            ids = [f"#{r['supplier_id']} [{r['data_source']}]" for r in rows if normalize_key(r["name"]) == key]
            print(f"   {key!r}: " + ", ".join(ids))
    print("   none" if not found else "")

    print("3. Listed on staff tab but NOT on the Public Portal (no published award):")
    for r in rows:
        if not public.get(r["supplier_id"]):
            print(f"   #{r['supplier_id']} [{r['data_source']}] {r['name']!r}  bids={r['bids']} awards={r['awards']}")


if __name__ == "__main__":
    main()
