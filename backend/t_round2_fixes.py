"""
backend/t_round2_fixes.py - ISOLATED, SIMULATED tests for the seven fixes of 2026-12-27, with the 2024-2025 public
dataset loaded (SQLite stand-in, same as t_features.py; MariaDB and Neo4j are never touched).

Run from backend/:   python t_round2_fixes.py [screenshot folder]     (the browser part is skipped without Chrome)

  1 award documents list   2 one supplier profile   3 savings with lots   4 closed notices on the portal
  5 PMR in the GPPB form   6 re-posting a failed bidding   7 correcting a saved entry
"""
import io
import os
import sys
import threading

HERE = os.path.dirname(os.path.abspath(__file__))
SHOTS = sys.argv[1] if len(sys.argv) > 1 else None
src = open(os.path.join(HERE, "t_features.py"), encoding="utf-8").read()
exec(compile(src[:src.index('print("=== W. Procurement workflow ===")')], "t_features_setup", "exec"))

from openpyxl import load_workbook  # noqa: E402

import import_public_records as ipr  # noqa: E402

c = FakeConnection()
ipr.import_rows(c.cursor(), ipr.read_workbook(os.path.join(HERE, "..", "data", "santa_rosa_philgeps_2024_2025.xlsx")), 1)
c._conn.executescript(DOCS_TABLE)
c._conn.execute("UPDATE procurements SET procurement_class='Goods' WHERE reference_no='SR-2026-002'")
c.commit()
c.close()
NTP_TABLE = """CREATE TABLE goods_notices_to_proceed (procurement_id INTEGER PRIMARY KEY, ntp_no TEXT NOT NULL UNIQUE,
  ntp_date DATE NOT NULL, recorded_by INTEGER, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);"""


def d(n):
    return (TODAY + timedelta(days=n)).isoformat()


def post(client, ref, step, body):
    r = client.post(f"/api/procurements/{ref}/{step}", json=body, headers=H)
    return r.status_code, r.get_json()


def must(client, ref, step, body):
    code, j = post(client, ref, step, body)
    assert code == 200, (ref, step, code, j)
    return j


def award(ref, supplier, amount, k, notice=True, contract=True):
    if notice:
        must(sec, ref, "notice", {"noticeType": "ITB", "philgepsRef": f"99{k}", "publishedDate": d(-60), "deadline": d(-45)})
    must(sec, ref, "bids", {"bids": [{"supplier": supplier, "amount": amount},
                                     {"supplier": f"Rival {k} Trading", "amount": amount + 500}], "confirmSimilarSuppliers": True})
    bids = sec.get(f"/api/procurements/{ref}/workflow").get_json()["bids"]
    must(mem, ref, "resolution", {"resolutionNo": f"RES-{k}", "recommendation": "LCRB", "recommendedBidId": bids[0]["bidId"],
                                  "postQualificationDone": True, "resolutionDate": d(-30)})
    must(sec, ref, "award", {"noaNo": f"NOA-{k}", "awardDate": d(-25)})
    if contract:
        must(sec, ref, "contract", {"contractNo": f"CON-{k}", "contractDate": d(-20)})


def book(client, url):
    r = client.get(url)
    assert r.status_code == 200, (url, r.status_code, r.get_data()[:300])
    return load_workbook(io.BytesIO(r.get_data()))


S = "Laguna Prime Trading"
pub = [r[0] for r in q("SELECT reference_no FROM procurements WHERE data_source='public' AND status='Posted (ITB/RFQ)' "
                       "AND archived_at IS NULL AND fiscal_year=2025 AND CAST(abc AS REAL) > 100000 ORDER BY procurement_id LIMIT 1")]
winners0 = {r[0] for r in q("SELECT DISTINCT procurement_id FROM award_notices")}

print("=== 3. Dashboard savings with lots (imported records only) ===")
abc, awarded = q("SELECT SUM(CAST(abc AS REAL)), (SELECT SUM(CAST(awarded_amount AS REAL)) FROM award_notices) FROM procurements "
                 "WHERE procurement_id IN (SELECT procurement_id FROM award_notices)")[0]
k = sec.get("/api/dashboard").get_json()["kpis"]
check("savings = ABC of the awarded projects minus all lots", abs(k["savings"] - (abc - awarded)) < 1, (k["savings"], abc - awarded))
check("...which is 331,775.64 for the imported records, not 11.28M", abs(k["savings"] - 331775.64) < 1, k["savings"])
lots = q("SELECT p.reference_no FROM award_notices a JOIN procurements p ON p.procurement_id=a.procurement_id GROUP BY 1 HAVING COUNT(*)>1")
LOT = lots[0][0]
wf = sec.get(f"/api/procurements/{LOT}/workflow").get_json()
check("project details list both lots and their total", len(wf["award"]["lots"]) == 2 and abs(wf["award"]["amount"] - 16830530) < 1, wf["award"])

print("=== 2. One supplier, imported and encoded records together ===")
award("SR-2026-001", S, 4500000, 1)
award("SR-2026-002", S, 440000, 2, contract=False)
award(pub[0], S, 90000, 3, notice=False)
sids = [r[0] for r in q("SELECT supplier_id FROM suppliers WHERE name=?", (S,))]
check("(setup) the supplier has two records in the database", len(sids) == 2, sids)
profiles = [sec.get(f"/api/suppliers/{i}/profile").get_json()["profile"] for i in sids]
check("either record opens the same profile, with all three awards",
      all({a["id"] for a in p["awards"]} == {"SR-2026-001", "SR-2026-002", pub[0]} for p in profiles), [p["awards"] for p in profiles])
check("total awarded value covers both", all(abs(p["totals"]["awardedValue"] - 5030000) < 0.01 for p in profiles), profiles[0]["totals"])
lst = [s for s in sec.get("/api/suppliers").get_json()["suppliers"] if s["name"] == S]
check("supplier list shows one line with both sources", len(lst) == 1 and lst[0]["sources"] == ["encoded", "public"] and lst[0]["awards"] == 3, lst)

print("=== 1. Award documents per project ===")
cl = sec.get("/api/document-checklist").get_json()
item = {i["id"]: i for i in cl["items"]}
check("before the migration the list still works and says so", cl["goodsNtpInstalled"] is False)
code, j = post(sec, "SR-2026-002", "goods-ntp", {"docNo": "N", "docDate": d(-1)})
check("goods NTP before the contract is refused", code == 409, (code, j))
must(sec, "SR-2026-002", "contract", {"contractNo": "CON-2", "contractDate": d(-20)})
code, j = post(sec, "SR-2026-002", "goods-ntp", {"docNo": "N", "docDate": d(-1)})
check("goods NTP without its table: clear message, not a crash", code == 503 and "migrate_goods_ntp" in j["message"], (code, j))
check("contract missing until recorded", item["SR-2026-002"]["missing"] == ["contract", "ntp"], item["SR-2026-002"])
c = FakeConnection()
c._conn.executescript(NTP_TABLE)
c.close()
code, j = post(sec, "SR-2026-002", "goods-ntp", {"docNo": "NTP-G1", "docDate": d(-21)})
check("NTP before the contract date is refused", code == 400 and "docDate" in j["errors"], j)
must(sec, "SR-2026-002", "goods-ntp", {"docNo": "NTP-G1", "docDate": d(-19)})
code, j = post(sec, "SR-2026-002", "goods-ntp", {"docNo": "NTP-G2", "docDate": d(-19)})
check("a second NTP is refused", code == 409, j)
cl = sec.get("/api/document-checklist").get_json()
item = {i["id"]: i for i in cl["items"]}
check("goods project complete after its NTP", item["SR-2026-002"]["missing"] == [] and item["SR-2026-002"]["docs"]["ntp"]["no"] == "NTP-G1")
check("works project still misses its NTP", item["SR-2026-001"]["missing"] == ["ntp"], item["SR-2026-001"])
check("every awarded project is listed, not only five", len(cl["items"]) == len(winners0) + 3, (len(cl["items"]), len(winners0)))
c = FakeConnection()
c.cursor().execute("INSERT INTO procurement_documents (procurement_id, doc_type, title, original_name, stored_name, mime_type, "
                   "size_bytes, sha256) VALUES (100, 'Notice to Proceed', 'NTP', 'n.pdf', 'n1', 'application/pdf', 1, 'x')")
c.commit()
c.close()
i1 = {i["id"]: i for i in sec.get("/api/document-checklist").get_json()["items"]}["SR-2026-001"]
check("an uploaded file counts as on record", i1["missing"] == [] and i1["docs"]["ntp"] == {"no": None, "date": None, "file": True, "onRecord": True}, i1)
y = sec.get("/api/document-checklist?year=2024").get_json()
check("year filter", y["items"] and all(i["year"] == 2024 for i in y["items"]))
w = book(sec, "/api/reports/document-checklist.xlsx?show=ntp&year=2024").active
check("Excel holds the same rows", sum(1 for r in w.iter_rows(values_only=True) if str(r[0]).startswith("PG-"))
      == sum(1 for i in y["items"] if "ntp" in i["missing"]))
check("public visitors cannot open the list", anon.get("/api/document-checklist").status_code == 401)

print("=== 6. Re-posting a failed bidding ===")
F = "SR-2026-003"
must(sec, F, "notice", {"noticeType": "ITB", "philgepsRef": "777", "publishedDate": d(-60), "deadline": d(-45)})
must(sec, F, "bids", {"bids": [{"supplier": "Solo Trading", "amount": 1000}]})
must(mem, F, "resolution", {"resolutionNo": "RES-F", "recommendation": "FAIL", "resolutionDate": d(-20)})
for name, body, field in (("the old PhilGEPS number", {"philgepsRef": "777", "publishedDate": d(-5)}, "philgepsRef"),
                          ("a posting date before the old deadline", {"philgepsRef": "778", "publishedDate": d(-50)}, "publishedDate"),
                          ("a posting date before the failure was declared", {"philgepsRef": "778", "publishedDate": d(-30)}, "publishedDate")):
    code, j = post(sec, F, "notice", {"noticeType": "ITB", "deadline": d(10), **body})
    check(f"re-posting with {name} is refused", code == 400 and field in j["errors"], (code, j))
check("a BAC Member cannot re-post", post(mem, F, "notice", {})[0] == 403)
must(sec, F, "notice", {"noticeType": "ITB", "philgepsRef": "778", "publishedDate": d(-5), "deadline": d(10)})
wf = sec.get(f"/api/procurements/{F}/workflow").get_json()
check("open again: no bids, no resolution, history kept", wf["procurement"]["status"] == "Posted (ITB/RFQ)" and not wf["bids"]
      and wf["resolution"] is None and wf["notice"]["philgepsRef"] == "778"
      and wf["earlierBiddings"]["notices"][0]["philgepsRef"] == "777"
      and wf["earlierBiddings"]["failures"][0]["resolutionNo"] == "RES-F", wf)
reg = {r["id"]: r for r in sec.get("/api/procurements").get_json()["procurements"]}
check("registry no longer shows the failure as the current resolution", not reg[F].get("resolution"), reg[F])

print("=== 4. Public Portal: open and past notices ===")
pp = anon.get("/api/public/procurements").get_json()["procurements"]
posted = {p["id"]: p for p in pp if p["status"] == "Posted (ITB/RFQ)"}
check("only the re-posted project is open", [i for i, p in posted.items() if p["open"]] == [F])
check("open means the deadline is today or later", all(p["open"] == ((p["deadline"] or "") >= d(0)) for p in posted.values()))
check("the project awarded by lots is published with the total",
      any(p["id"] == LOT and abs(p["contractAmount"] - 16830530) < 1 for p in pp if p["status"] == "Awarded"))

print("=== 7. Correct entry ===")
R = "SR-2026-002"


def entries(client=sec, ref=R):
    return {e["key"]: e for e in client.get(f"/api/procurements/{ref}/corrections").get_json()["entries"]}


def fix(changes, reason="Typing error in the first entry", client=sec, ref=R):
    e = entries(client, ref)
    return post(client, ref, "corrections", {"reason": reason, "changes": {k: {"from": e[k]["value"], "to": v} for k, v in changes.items()}})


e = entries()
bid = next(k for k, x in e.items() if x["label"] == S)
rival = next(k for k, x in e.items() if x["label"].startswith("Rival"))
noa = next(k for k in e if k.startswith("noaNo."))
con = next(k for k in e if k.startswith("contractNo."))
cdate = next(k for k in e if k.startswith("contractDate."))
code, j = fix({bid: "439000", noa: "NOA-2-FIXED", con: "CON-2-FIXED"})
check("bid amount, NOA number and contract number corrected", code == 200, (code, j))
wf = sec.get(f"/api/procurements/{R}/workflow").get_json()
check("the awarded amount follows the winning bid", wf["award"]["amount"] == 439000 and wf["award"]["noaNo"] == "NOA-2-FIXED"
      and wf["award"]["contractNo"] == "CON-2-FIXED", wf["award"])
log = q("SELECT detail FROM activity_log WHERE action='Entry corrected' ORDER BY log_id DESC LIMIT 1")[0][0]
check("log keeps old value, new value and reason", "440,000.00 -> 439,000.00" in log and "NOA-2 -> NOA-2-FIXED" in log and "Typing error" in log, log)
before = q("SELECT * FROM bids ORDER BY bid_id"), q("SELECT * FROM award_notices ORDER BY award_id")
for name, args, want in (("without a reason", ({noa: "X"}, ""), "reason"), ("with a too short reason", ({noa: "X"}, "typo"), "reason"),
                         ("above the ABC", ({bid: "99999999"},), bid), ("to an NOA number in use", ({noa: "NOA-1"},), noa),
                         ("of the contract to before the award", ({cdate: d(-26)},), cdate),
                         ("to a future date", ({cdate: d(3)},), cdate), ("to an empty number", ({noa: ""},), noa)):
    code, j = fix(*args)
    check(f"correction {name} is refused", code == 400 and want in j["errors"], (code, j))
code, j = post(sec, R, "corrections", {"reason": "Typing error in entry", "changes": {noa: {"from": "NOA-OLD", "to": "Y"}}})
check("someone else changed it first: refused", code == 409 and j["code"] == "stale", (code, j))
check("refused corrections change nothing", before == (q("SELECT * FROM bids ORDER BY bid_id"), q("SELECT * FROM award_notices ORDER BY award_id")))
code, j = fix({rival: "438000"})
check("ranks are recomputed and a changed lowest bid is pointed out", code == 200 and j["warnings"]
      and [b["rank"] for b in sec.get(f"/api/procurements/{R}/workflow").get_json()["bids"] if b["supplier"] == S] == [2], j)
check("BAC Member corrects only the resolution", set(entries(mem)) == {"resolutionNo", "resolutionDate"}
      and fix({"resolutionNo": "RES-2-FIXED"}, client=mem)[0] == 200)
check("the administrator cannot correct entries", adm.get(f"/api/procurements/{R}/corrections").status_code == 403)
lot_keys = [k for k in entries(ref=LOT) if k.startswith("lotAmount.")]
code, j = fix({lot_keys[0]: "10952000"}, ref=LOT)
check("a lot amount can be corrected; the total follows", code == 200 and len(lot_keys) == 2
      and abs(sec.get(f"/api/procurements/{LOT}/workflow").get_json()["award"]["amount"] - (16830530 - 580)) < 1, (code, j))

print("=== 5. PMR in the GPPB form ===")


def sections(wb):
    out, totals = {}, {}
    for sh in wb:
        name = None
        for r in sh.iter_rows(values_only=True):
            v = [x for x in r if x not in (None, "")]
            if not v:
                continue
            first = str(v[0]).strip()
            if first.upper().startswith(("COMPLETED", "ON-GOING", "ONGOING", "FAILED", "CANCELLED")):
                name = first.upper()
            elif any(str(x).startswith(("PG-", "SR-")) for x in v[:2]):
                out.setdefault(name, []).append(next(str(x) for x in v[:2] if str(x).startswith(("PG-", "SR-"))))
            elif first.lower().startswith(("total", "allotted")) or "savings" in first.lower():
                totals.setdefault(sh.title, []).append(v)
    return out, totals


s24, t24 = sections(book(sec, "/api/reports/pmr-gppb.xlsx?fy=2024&asOf=" + d(0)))
s25, _ = sections(book(sec, "/api/reports/pmr-gppb.xlsx?fy=2025&asOf=" + d(0)))
s26, _ = sections(book(sec, "/api/reports/pmr-gppb.xlsx?asOf=" + d(0)))
flat = lambda s: {x for v in s.values() for x in v}                                  # noqa: E731
year = lambda refs: {r[0] for r in q("SELECT DISTINCT fiscal_year FROM procurements WHERE reference_no IN (%s)" % ",".join("?" * len(refs)), tuple(refs))}  # noqa: E731
check("each year has its own report", year(list(flat(s24))[:900]) == {2024} and year(list(flat(s25))[:900]) == {2025} and year(flat(s26)) == {2026},
      (len(flat(s24)), len(flat(s25)), flat(s26)))
failed = {r[0] for r in q("SELECT reference_no FROM procurements WHERE status='Failed Bidding' AND archived_at IS NULL")}
in_failed = {x for s in (s24, s25) for n, v in s.items() if n and n.startswith("FAILED") for x in v}
check("imported failed biddings are in the Failed section only", failed and in_failed == failed
      and not failed & {x for s in (s24, s25) for n, v in s.items() if not (n and n.startswith("FAILED")) for x in v}, (len(failed), len(in_failed)))
for title, rows in t24.items():
    print("   ", title, rows)

print("=== Screens ===")
try:
    from playwright.sync_api import sync_playwright
    CHROME = os.environ.get("CHROME_PATH", "/usr/bin/google-chrome")
    browser_ok = os.path.exists(CHROME)
except ImportError:
    browser_ok = False
if not browser_ok:
    print("SKIPPED: playwright or Chrome not found (set CHROME_PATH)")
else:
    # a second failed bidding, to be posted again on screen
    c = FakeConnection()
    c._conn.execute("INSERT INTO procurements (procurement_id, reference_no, title, procuring_entity_id, end_user_unit, procurement_class, "
                    "mode_id, abc, fiscal_year, status, data_source) VALUES (9001, 'SR-2026-900', 'Street lights', 1, 'CEO', 'Goods', 1, 500000, 2026, "
                    "'Pre-Procurement', 'encoded')")
    c.commit()
    c.close()
    must(sec, "SR-2026-900", "notice", {"noticeType": "ITB", "philgepsRef": "880", "publishedDate": d(-60), "deadline": d(-45)})
    must(sec, "SR-2026-900", "bids", {"bids": [{"supplier": "Solo Trading", "amount": 1000}]})
    must(mem, "SR-2026-900", "resolution", {"resolutionNo": "RES-G", "recommendation": "FAIL", "resolutionDate": d(-20)})
    from werkzeug.serving import make_server
    import logging
    logging.getLogger("werkzeug").setLevel(logging.ERROR)
    server = make_server("127.0.0.1", 0, flask_app, threaded=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    URL, M, problems = f"http://127.0.0.1:{server.server_port}/", "window.workspaceManager", []

    def shot(page, name):
        if SHOTS:
            os.makedirs(SHOTS, exist_ok=True)
            page.screenshot(path=os.path.join(SHOTS, name + ".png"))

    with sync_playwright() as pw_:
        browser = pw_.chromium.launch(executable_path=CHROME, args=["--no-sandbox"])
        page = browser.new_context(viewport={"width": 1400, "height": 1000}, accept_downloads=True).new_page()
        page.on("pageerror", lambda x: problems.append(str(x)))
        page.goto(URL)
        page.select_option("#role", label="BAC Secretariat")
        page.fill("#username-field", "t_secretariat")
        page.fill("#password-field", PW["sec"])
        page.click("#login-form button[type=submit]")
        page.wait_for_selector("#main-application:not(.hidden)", timeout=15000)
        page.click("[data-dash-tab=records]")
        page.wait_for_selector("[data-doc-row]")
        n = len(sec.get("/api/document-checklist").get_json()["items"])
        check("the dashboard lists all awarded projects, in pages", f"of {n} projects" in page.inner_text("#pager-dashdocs"), page.inner_text("#pager-dashdocs"))
        shot(page, "1-award-documents")
        page.select_option("#dash-docs-show", "contract")
        check("filter: missing contract only", page.eval_on_selector_all("[data-doc-row]", "t => t.length && t.every(r => r.children[3].innerText.includes('Missing'))"))
        with page.expect_download() as dl:
            page.click("text=Export this list")
        check("export button downloads the filtered list", dl.value.suggested_filename.startswith("Award_Documents"))
        page.select_option("#dash-docs-show", "")
        page.fill("#dash-docs-search", S)
        check("search by supplier", page.locator("[data-doc-row]").count() == 3)
        page.click(f"[data-doc-row='{R}'] button")
        page.wait_for_selector("#pd-flow >> text=Recorded steps")
        flow = page.inner_text("#pd-flow")
        check("details show the goods NTP and a Correct entry button", "NTP-G1" in flow and "Correct entry" in flow, flow)
        shot(page, "2-details-goods-ntp")
        page.click("#pd-flow >> text=Correct entry")
        page.wait_for_selector("#ce-reason")
        shot(page, "3-correct-entry")
        page.fill(f"[data-field='{noa}']", "NOA-UI")
        page.click("#modal-confirm")
        check("a reason is demanded on screen", "reason" in page.inner_text("#modal-error").lower())
        page.fill("#ce-reason", "Wrong number typed from the signed copy")
        page.click("#modal-confirm")
        page.wait_for_selector("#modal", state="hidden")
        check("the correction is saved", q("SELECT COUNT(*) FROM award_notices WHERE notice_no='NOA-UI'")[0][0] == 1)
        page.click('.nav-btn[data-page="procurement"]')
        page.fill("#registry-search", "SR-2026-900")
        page.click("#ledger-table-body >> text=Re-post")
        page.wait_for_selector("#m-ref")
        shot(page, "4-repost")
        page.fill("#m-ref", "881")
        page.click("#modal-confirm")
        page.wait_for_selector("#modal", state="hidden")
        check("re-posted from the registry", q("SELECT status FROM procurements WHERE procurement_id=9001")[0][0] == "Posted (ITB/RFQ)")
        page.fill("#registry-search", "SR-2026-003")
        page.evaluate(f"{M}.openProjectDetails('SR-2026-003')")
        page.wait_for_selector("#pd-flow >> text=Recorded steps")
        check("details show the earlier failed bidding", "Earlier bidding failed" in page.inner_text("#pd-flow"))
        shot(page, "5-details-reposted")
        page.keyboard.press("Escape")
        page.click('.nav-btn[data-page="reports"]')
        page.wait_for_function("document.querySelectorAll('#gppb-year option').length > 2")
        page.select_option("#gppb-year", "2024")
        with page.expect_download() as dl:
            page.click("text=Excel (GPPB form)")
        check("the PMR of the chosen year is downloaded", "fy=2024" in dl.value.url, dl.value.url)
        shot(page, "6-reports-year")
        page.click('.nav-btn[data-page="suppliers"]')
        page.wait_for_selector("#sup-body >> text=" + S)
        page.fill("#sup-search", S)
        page.dispatch_event("#sup-search", "input")
        check("supplier shown once with both sources", page.inner_text("#sup-body").count(S) == 1 and "PhilGEPS public records" in page.inner_text("#sup-body"),
              page.inner_text("#sup-body")[:300])
        page.locator("#sup-body tr", has_text=S).locator("text=Profile").click()
        page.wait_for_selector("#sp-year")
        shot(page, "7-supplier-profile")
        page.keyboard.press("Escape")
        for width in (1400, 375):
            pp_ = browser.new_page(viewport={"width": width, "height": 900})
            pp_.on("pageerror", lambda x: problems.append(str(x)))
            pp_.goto(URL)
            pp_.evaluate(f"{M}.enterPublicMode()")
            pp_.wait_for_selector("#pub-opps-body .font-mono")
            check(f"portal ({width}px): only open notices under Open Bidding Opportunities", pp_.locator("#pub-opps-body tr").count() == 2)
            shot(pp_, f"8-portal-open-{width}")
            pp_.click(".subtab-btn:has-text('Past Notices')")
            check(f"portal ({width}px): closed notices under Past Notices", pp_.locator("#pub-past-body tr").count() == 10)
            shot(pp_, f"9-portal-past-{width}")
        page.set_viewport_size({"width": 375, "height": 800})
        page.evaluate(f"{M}.switchPage('dashboard'); {M}.switchDashTab('records')")
        page.wait_for_timeout(500)
        check("the documents list fits a phone screen", page.evaluate("document.documentElement.scrollWidth") <= 375)
        shot(page, "10-award-documents-phone")
        browser.close()
    check("no page errors", not problems, problems)

print(f"\nTOTAL: {sum(RESULTS)}/{len(RESULTS)} passed  (SIMULATED - SQLite stand-in for MariaDB, no Neo4j)")
sys.exit(0 if all(RESULTS) else 1)
