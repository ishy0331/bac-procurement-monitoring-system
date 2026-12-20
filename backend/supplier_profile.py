"""
backend/supplier_profile.py - Detailed supplier summary (READ-ONLY): every bid and award of one supplier.

    build_profile(cur, supplier_id)  -> dict or None   (cur = dictionary cursor)
    build_summary(cur, year=None, supplier=None) -> list of one summary row per supplier

Only City records (data_source sample, encoded or public) and procurements that are not archived are counted.
"Co-bidders" are other suppliers that bid in the same procurements; they help the BAC see who competes with whom.
"""

from collections import defaultdict
from datetime import date, datetime
from decimal import Decimal

SOURCES = ("sample", "encoded", "public")
_IN = "(" + ", ".join(["%s"] * len(SOURCES)) + ")"


def _f(v):
    return float(v) if isinstance(v, Decimal) else (float(v) if v is not None else None)


def _d(v):
    if v is None:
        return None
    if isinstance(v, datetime):
        return v.date().isoformat()
    if isinstance(v, date):
        return v.isoformat()
    return str(v)[:10]


BIDS_SQL = f"""
SELECT b.bid_id, b.supplier_id, b.bid_amount, b.rank_no, p.procurement_id, p.reference_no, p.title, p.abc,
       p.status, p.fiscal_year, p.procurement_class, m.name AS mode_name, n.bids_received
FROM bids b
JOIN procurements p ON p.procurement_id = b.procurement_id
JOIN procurement_modes m ON m.mode_id = p.mode_id
LEFT JOIN bid_notices n ON n.notice_id = b.notice_id
WHERE p.data_source IN {_IN} AND p.archived_at IS NULL
"""
AWARDS_SQL = f"""
SELECT a.award_id, a.supplier_id, a.bid_id, a.procurement_id, a.notice_no, a.award_date, a.awarded_amount,
       p.reference_no, p.title, p.abc, p.fiscal_year, m.name AS mode_name
FROM award_notices a
JOIN procurements p ON p.procurement_id = a.procurement_id
JOIN procurement_modes m ON m.mode_id = p.mode_id
WHERE p.data_source IN {_IN} AND p.archived_at IS NULL
"""


def _load(cur, year=None):
    cur.execute(BIDS_SQL, SOURCES)
    bids = [b for b in cur.fetchall() if year is None or b["fiscal_year"] == year]
    cur.execute(AWARDS_SQL, SOURCES)
    awards = [a for a in cur.fetchall() if year is None or a["fiscal_year"] == year]
    return bids, awards


def build_profile(cur, supplier_id, year=None):
    cur.execute(f"SELECT supplier_id, name, address, city, province, philgeps_reg_no, data_source FROM suppliers "
                f"WHERE supplier_id = %s AND data_source IN {_IN}", (supplier_id,) + SOURCES)
    s = cur.fetchone()
    if s is None:
        return None
    cur.execute("SELECT p.full_name, r.position FROM supplier_representatives r JOIN persons p "
                "ON p.person_id = r.person_id WHERE r.supplier_id = %s ORDER BY p.full_name", (supplier_id,))
    reps = [{"name": r["full_name"], "position": r["position"]} for r in cur.fetchall()]
    bids, awards = _load(cur, year)
    mine_b = [b for b in bids if b["supplier_id"] == supplier_id]
    mine_a = [a for a in awards if a["supplier_id"] == supplier_id]
    won_procs = {a["procurement_id"] for a in mine_a}
    bid_procs = {b["procurement_id"] for b in mine_b}
    names = {}
    cur.execute(f"SELECT supplier_id, name FROM suppliers WHERE data_source IN {_IN}", SOURCES)
    for r in cur.fetchall():
        names[r["supplier_id"]] = r["name"]
    co = defaultdict(lambda: {"times": 0, "theyWon": 0})
    winner_of = {a["procurement_id"]: a["supplier_id"] for a in awards}
    for b in bids:
        if b["procurement_id"] in bid_procs and b["supplier_id"] != supplier_id:
            c = co[b["supplier_id"]]
            c["times"] += 1
            if winner_of.get(b["procurement_id"]) == b["supplier_id"]:
                c["theyWon"] += 1
    total_value = sum(_f(a["awarded_amount"]) or 0 for a in mine_a)
    total_abc = sum(_f(a["abc"]) or 0 for a in mine_a)
    all_value = sum(_f(a["awarded_amount"]) or 0 for a in awards)
    per_year = defaultdict(lambda: {"bids": 0, "awards": 0, "value": 0.0})
    for b in mine_b:
        per_year[b["fiscal_year"]]["bids"] += 1
    for a in mine_a:
        y = per_year[a["fiscal_year"]]
        y["awards"] += 1
        y["value"] += _f(a["awarded_amount"]) or 0
    award_rows = sorted(({
        "id": a["reference_no"], "title": a["title"], "mode": a["mode_name"], "year": a["fiscal_year"],
        "noaNo": a["notice_no"], "awardDate": _d(a["award_date"]), "abc": _f(a["abc"]),
        "amount": _f(a["awarded_amount"]),
    } for a in mine_a), key=lambda x: x["awardDate"] or "", reverse=True)
    bid_rows = sorted(({
        "id": b["reference_no"], "title": b["title"], "mode": b["mode_name"], "year": b["fiscal_year"],
        "amount": _f(b["bid_amount"]), "rank": b["rank_no"], "bidsReceived": b["bids_received"],
        "won": b["procurement_id"] in won_procs, "status": b["status"],
    } for b in mine_b), key=lambda x: (x["year"] or 0, x["id"]), reverse=True)
    flags = []
    single = [b for b in mine_b if b["bids_received"] == 1 and b["procurement_id"] in won_procs]
    if single:
        flags.append(f"Won {len(single)} procurement(s) where it was the only bidder.")
    if all_value and len(awards) >= 3 and total_value / all_value >= 0.40:
        flags.append(f"Holds {round(total_value / all_value * 100, 1)}% of the total awarded value.")
    not_lowest = [a for a in mine_a if any(b["bid_id"] == a["bid_id"] and b["rank_no"] not in (None, 1) for b in mine_b)]
    if not_lowest:
        flags.append(f"{len(not_lowest)} award(s) went to a bid that was not ranked first.")
    return {
        "id": s["supplier_id"], "name": s["name"],
        "address": ", ".join(x for x in (s["address"], s["city"], s["province"]) if x),
        "philgepsRegNo": s["philgeps_reg_no"], "dataSource": s["data_source"], "representatives": reps,
        "year": year,
        "totals": {"bids": len(mine_b), "procurementsJoined": len(bid_procs | won_procs), "awards": len(mine_a),
                   "winRate": round(len(won_procs & bid_procs) / len(bid_procs) * 100, 1) if bid_procs else None,
                   "awardedValue": round(total_value, 2), "abcOfAwards": round(total_abc, 2),
                   "savings": round(total_abc - total_value, 2),
                   "shareOfAllAwards": round(total_value / all_value * 100, 1) if all_value else None},
        "perYear": [{"year": y, **{k: (round(v, 2) if isinstance(v, float) else v) for k, v in d.items()}}
                    for y, d in sorted(per_year.items(), key=lambda kv: kv[0] or 0, reverse=True)],
        "awards": award_rows, "bids": bid_rows,
        "coBidders": sorted(({"id": k, "name": names.get(k, "?"), **v} for k, v in co.items()),
                            key=lambda x: -x["times"])[:15],
        "flags": flags,
    }


def build_summary(cur, year=None, supplier=None):
    """One row per supplier with at least one bid or award (in the year, when given)."""
    bids, awards = _load(cur, year)
    cur.execute(f"SELECT supplier_id, name, city, province, data_source FROM suppliers WHERE data_source IN {_IN}",
                SOURCES)
    info = {r["supplier_id"]: r for r in cur.fetchall()}
    rows = defaultdict(lambda: {"bids": 0, "awards": 0, "value": 0.0, "abc": 0.0, "procs": set(), "won": set(),
                                "first": None, "last": None})
    for b in bids:
        r = rows[b["supplier_id"]]
        r["bids"] += 1
        r["procs"].add(b["procurement_id"])
    for a in awards:
        r = rows[a["supplier_id"]]
        r["awards"] += 1
        r["won"].add(a["procurement_id"])
        r["value"] += _f(a["awarded_amount"]) or 0
        r["abc"] += _f(a["abc"]) or 0
        d = _d(a["award_date"])
        if d:
            r["first"] = min(r["first"] or d, d)
            r["last"] = max(r["last"] or d, d)
    total = sum(r["value"] for r in rows.values())
    term = (supplier or "").strip().lower()
    out = []
    for sid, r in rows.items():
        s = info.get(sid)
        if s is None or (term and term not in s["name"].lower()):
            continue
        out.append({"id": sid, "name": s["name"], "location": ", ".join(x for x in (s["city"], s["province"]) if x),
                    "bids": r["bids"], "awards": r["awards"],
                    "winRate": round(len(r["won"] & r["procs"]) / len(r["procs"]) * 100, 1) if r["procs"] else None,
                    "value": round(r["value"], 2), "savings": round(r["abc"] - r["value"], 2),
                    "share": round(r["value"] / total * 100, 1) if total else 0.0,
                    "firstAward": r["first"], "lastAward": r["last"]})
    out.sort(key=lambda x: (-x["value"], -x["awards"], x["name"]))
    return out
