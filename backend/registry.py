"""
backend/registry.py - READ-ONLY procurement registry for proctest19.html.

Returns Santa Rosa procurement records (data_source 'sample' or 'encoded')
in exactly the object shape the frontend already uses in this.registry:

    id, title, unit, mode, category, abc, timeline, status, bidder, bidAmount,
    bids, philgeps, deadline, resolution, basis, noa, awardDate, noticeType

plus one extra field the current page ignores: dataSource.

Money is returned as JSON numbers, dates as "YYYY-MM-DD" strings.
This module only runs SELECT statements; it never changes data.
"""

from datetime import date, datetime
from decimal import Decimal

# One row per Santa Rosa procurement.
#   n  = the latest bid notice      (highest notice_id for the procurement)
#   r  = the latest BAC resolution  (highest resolution_id)
#   a  = the latest award notice    (highest award_id)
#   sb = the bid shown in the registry ("shown bid"):
#          1. the awarded bid, else
#          2. the bid recommended by the latest resolution, else
#          3. the lowest-ranked bid recorded under the latest notice
#   s  = the supplier of the shown bid
REGISTRY_SQL = """
SELECT
    p.procurement_id,
    p.reference_no,
    p.title,
    p.end_user_unit,
    p.procurement_class,
    p.abc,
    p.target_timeline,
    p.status,
    p.data_source,
    p.fiscal_year,
    m.name                AS mode_name,
    n.notice_type,
    n.philgeps_ref,
    n.submission_deadline,
    n.bids_received,
    r.resolution_no,
    r.recommendation,
    a.notice_no           AS award_notice_no,
    a.award_date,
    a.published_date      AS award_philgeps_date,
    ct.contract_no,
    ct.contract_date,
    sb.bid_amount         AS shown_bid_amount,
    s.name                AS shown_supplier_name
FROM procurements p
JOIN procurement_modes m
       ON m.mode_id = p.mode_id
LEFT JOIN bid_notices n
       ON n.notice_id = (SELECT MAX(n2.notice_id)
                           FROM bid_notices n2
                          WHERE n2.procurement_id = p.procurement_id)
LEFT JOIN bac_resolutions r
       ON r.resolution_id = (SELECT MAX(r2.resolution_id)
                               FROM bac_resolutions r2
                              WHERE r2.procurement_id = p.procurement_id)
      -- after a re-posting, the failure of the earlier bidding is not the current resolution
      AND (r.recommendation <> 'FAIL' OR p.status = 'Failed Bidding')
LEFT JOIN award_notices a
       ON a.award_id = (SELECT MAX(a2.award_id)
                          FROM award_notices a2
                         WHERE a2.procurement_id = p.procurement_id)
LEFT JOIN contracts ct
       ON ct.contract_id = a.contract_id
LEFT JOIN bids sb
       ON sb.bid_id = COALESCE(
              a.bid_id,
              r.recommended_bid_id,
              (SELECT b3.bid_id
                 FROM bids b3
                WHERE b3.notice_id = n.notice_id
                ORDER BY b3.rank_no IS NULL, b3.rank_no, b3.bid_amount, b3.bid_id
                LIMIT 1))
LEFT JOIN suppliers s
       ON s.supplier_id = sb.supplier_id
WHERE p.data_source IN ('sample', 'encoded', 'public')
  AND p.archived_at IS NULL           -- archived (soft-deleted) records are hidden
ORDER BY p.procurement_id DESC      -- newest record first
"""

# Same labels the frontend already displays (see logResolution in proctest19.html).
BASIS_LABELS = {
    "LCRB": "Lowest Calculated Responsive Bid (LCRB)",
    "SCRB": "Single Calculated Responsive Bid (SCRB)",
    "FAIL": "Failure of Bidding",
}


def _number(value):
    """DECIMAL -> JSON number (the database itself keeps the exact value)."""
    if value is None:
        return None
    if isinstance(value, Decimal):
        return float(value)
    return value


def _iso_date(value):
    """DATE/DATETIME -> 'YYYY-MM-DD' (the format parseD() in the page expects)."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    return str(value)[:10]


def row_to_frontend(row):
    """Map one SQL row (a dict) to the frontend's procurement object."""
    return {
        "id": row["reference_no"],
        "title": row["title"],
        "unit": row["end_user_unit"],
        "mode": row["mode_name"],
        "category": row["procurement_class"],
        "abc": _number(row["abc"]),
        "timeline": row["target_timeline"],
        "status": row["status"],
        "bidder": row["shown_supplier_name"] or "",
        "bidAmount": _number(row["shown_bid_amount"]),
        "bids": row["bids_received"],
        "philgeps": row["philgeps_ref"],
        "deadline": _iso_date(row["submission_deadline"]),
        "resolution": row["resolution_no"],
        "basis": BASIS_LABELS.get(row["recommendation"]),
        "noa": row["award_notice_no"],
        "awardDate": _iso_date(row["award_date"]),
        "noticeType": row["notice_type"],
        "contractNo": row.get("contract_no"),
        "contractDate": _iso_date(row.get("contract_date")),
        "noaPhilgepsDate": _iso_date(row.get("award_philgeps_date")),
        "dataSource": row["data_source"],
        "fiscalYear": row.get("fiscal_year"),
    }


def fetch_registry(conn):
    """Run the read-only registry query on an open connection."""
    cur = conn.cursor(dictionary=True)
    try:
        cur.execute(REGISTRY_SQL)
        rows = cur.fetchall()
    finally:
        cur.close()
    items = [row_to_frontend(row) for row in rows]
    # Notice to Proceed / Purchase Order (table implementation_docs; absent until migrate_round5.py is run).
    try:
        cur = conn.cursor(dictionary=True)
        cur.execute("SELECT p.reference_no, i.doc_type, i.doc_no, i.doc_date, i.delivery_date, i.accepted_date "
                    "FROM implementation_docs i JOIN procurements p ON p.procurement_id = i.procurement_id")
        impl = {r["reference_no"]: {"type": r["doc_type"], "docNo": r["doc_no"], "docDate": _iso_date(r["doc_date"]),
                                    "deliveryDate": _iso_date(r["delivery_date"]),
                                    "acceptedDate": _iso_date(r["accepted_date"])} for r in cur.fetchall()}
        cur.close()
    except Exception as exc:
        if getattr(exc, "errno", None) != 1146:
            raise
        impl = {}
    # Notice to Proceed of goods projects (absent until migrate_goods_ntp.py is run).
    try:
        cur = conn.cursor(dictionary=True)
        cur.execute("SELECT p.reference_no, t.ntp_no, t.ntp_date FROM goods_notices_to_proceed t "
                    "JOIN procurements p ON p.procurement_id = t.procurement_id")
        ntp = {r["reference_no"]: {"docNo": r["ntp_no"], "docDate": _iso_date(r["ntp_date"])} for r in cur.fetchall()}
        cur.close()
    except Exception as exc:
        if getattr(exc, "errno", None) != 1146:
            raise
        ntp = {}
    for item in items:
        item["goodsNtp"] = ntp.get(item["id"])
        im = impl.get(item["id"])
        if im is not None:
            # For goods a PO can serve as the contract (saved under the same number and date; see workflow_api.py).
            im["servesAsContract"] = bool(im["type"] == "PO" and item.get("contractNo")
                                          and im["docNo"] == item["contractNo"]
                                          and im["docDate"] == item.get("contractDate"))
        item["implementation"] = im
    return items