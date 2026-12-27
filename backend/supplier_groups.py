"""
backend/supplier_groups.py - One business, one supplier (READ-ONLY).

The same business can have two supplier records: one 'encoded' (registered by the City, or typed in a bid of an
encoded procurement) and one 'public' (imported from PhilGEPS, or typed in a bid of an imported procurement).
Nothing is merged in the database. This module only tells the screens and reports which records belong together, so
the bids, awards and totals of a business are counted once, in one place.

Rules
  * Records are grouped when their match_key is the same (company name without punctuation, "Inc.", "Corp." ...).
  * Records with DIFFERENT TINs are never grouped: they are different businesses with the same name.
  * 'sample' (fictional) suppliers are never grouped with real ones.
"""

from collections import defaultdict

import field_crypto
from procurement_api import normalize_key

GROUPED = ("encoded", "public")
SOURCES = ("sample",) + GROUPED


class SupplierGroups:
    def __init__(self, rows):
        by_key = defaultdict(list)
        self.members = {}                # main supplier id -> [ids of the same business, main one first]
        self._main = {}                  # any supplier id -> main supplier id
        self.names = {}
        for r in rows:
            self.names[r["supplier_id"]] = r["name"]
            key = r["match_key"] or normalize_key(r["name"])
            if r["data_source"] in GROUPED and key:
                by_key[key].append(r)
            else:
                self._add([r["supplier_id"]])
        for group in by_key.values():
            tins = {t for t in (field_crypto.safe_decrypt(r["tin"]) for r in group if r["tin"]) if t}
            if len(tins) > 1:
                for r in group:
                    self._add([r["supplier_id"]])
            else:
                group.sort(key=lambda r: (GROUPED.index(r["data_source"]), r["supplier_id"]))
                self._add([r["supplier_id"] for r in group])

    def _add(self, ids):
        self.members[ids[0]] = ids
        for i in ids:
            self._main[i] = ids[0]

    def main(self, supplier_id):
        """The supplier id that stands for the business."""
        return self._main.get(supplier_id, supplier_id)

    def ids(self, supplier_id):
        """Every supplier id of the same business (the main one first)."""
        return self.members.get(self.main(supplier_id), [supplier_id])

    def name(self, supplier_id):
        return self.names.get(self.main(supplier_id), "?")


def load_groups(cur):
    """cur: dictionary cursor."""
    cur.execute("SELECT supplier_id, name, match_key, tin, data_source FROM suppliers "
                "WHERE data_source IN (%s, %s, %s) ORDER BY supplier_id", SOURCES)
    return SupplierGroups(cur.fetchall())
