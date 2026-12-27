"""
backend/t_ui_smoke.py - headless-browser smoke test of the screens (SIMULATED data, SQLite stand-in for MariaDB).

Run from backend/:   python t_ui_smoke.py        Needs:  pip install playwright  and a Chrome/Chromium on this computer
(set CHROME_PATH if it is not at /usr/bin/google-chrome). Skips itself, with a message, when either is missing.

It starts the real app on a free local port with the same fake database as t_features.py, signs in through the page
as Secretariat, BAC Member and Super Admin, opens every page and the new dialogs (APP, suppliers, Notice to Proceed /
Purchase Order, delivery, backups, GPPB PMR) and fails on any page error or console error.
"""
import os
import re
import sys
import threading

HERE = os.path.dirname(os.path.abspath(__file__))
src = open(os.path.join(HERE, "t_features.py"), encoding="utf-8").read()
setup = src[:src.index('print("=== W. Procurement workflow ===")')]
setup = setup.replace('sys.exit("TEST SAFETY', 'sys.exit("TEST SAFETY')
exec(compile(setup, "t_features_setup", "exec"))        # same fake database and app as t_features.py

try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("SKIPPED: playwright is not installed (pip install playwright)")
    sys.exit(0)
CHROME = os.environ.get("CHROME_PATH", "/usr/bin/google-chrome")
if not os.path.exists(CHROME):
    print("SKIPPED: Chrome not found at", CHROME, "(set CHROME_PATH)")
    sys.exit(0)

d = lambda n: (TODAY + timedelta(days=n)).isoformat()   # noqa: E731
# data for the screens: an approved APP line, a goods procurement taken to 'contract recorded'
r = sec.post("/api/app", headers=H, json={"papCode": "APP-UI-1", "title": "UI smoke project", "unit": "Engineering", "abc": "300000",
             "mode": "Public Bidding", "category": "Goods", "budgetClass": "MOOE", "fundSource": "General Fund"})
A = r.get_json()["line"]["id"]
sec.post(f"/api/app/{A}/submit", headers=H, json={}); mem.post(f"/api/app/{A}/decision", headers=H, json={"decision": "approve"})
sec.post("/api/app", headers=H, json={"papCode": "APP-UI-2", "title": "Waiting for the BAC", "unit": "GSO", "abc": "90000",
         "mode": "Small Value Procurement (Sec. 53.9)", "category": "Goods"})
r = sec.post("/api/procurements", headers=H, json={"title": "UI PO test", "abc": "200000", "unit": "GSO", "mode": "Public Bidding", "category": "Goods"})
REFUI = r.get_json()["procurement"]["id"]
sec.post(f"/api/procurements/{REFUI}/notice", headers=H, json={"noticeType": "ITB", "philgepsRef": "12680001", "publishedDate": d(-30), "deadline": d(-9)})
sec.post(f"/api/procurements/{REFUI}/bids", headers=H, json={"bids": [{"supplier": "UI Test Trading", "amount": "190000"}]})
bid = sec.get(f"/api/procurements/{REFUI}/workflow").get_json()["bids"][0]["bidId"]
mem.post(f"/api/procurements/{REFUI}/resolution", headers=H, json={"resolutionNo": "BAC-UI-1", "recommendation": "SCRB",
         "recommendedBidId": bid, "postQualificationDone": True, "resolutionDate": d(-6)})
sec.post(f"/api/procurements/{REFUI}/award", headers=H, json={"noaNo": "NOA-UI-1", "awardDate": d(-3), "contractNo": "CON-UI-1", "contractDate": d(-2)})

from werkzeug.serving import make_server  # noqa: E402
server = make_server("127.0.0.1", 0, flask_app, threaded=True)
PORT = server.server_port
threading.Thread(target=server.serve_forever, daemon=True).start()
URL = f"http://127.0.0.1:{PORT}/"

problems = []
checks = []


def ok(name, cond, detail=""):
    checks.append(bool(cond))
    print(f"  [{'PASS' if cond else 'FAIL'}] {name}" + ("" if cond else f"  -> {detail}"))


def new_page(browser, role_label, user, pw):
    ctx = browser.new_context(viewport={"width": 1400, "height": 900})
    page = ctx.new_page()
    page.on("pageerror", lambda e: problems.append(f"{role_label} page error: {e}"))
    page.on("console", lambda m: problems.append(f"{role_label} console: {m.text}") if m.type == "error" and "Failed to load resource" not in m.text else None)

    def _resp(resp):
        # no Neo4j in this test: the graph endpoints answer 503 on purpose; the cross-procurement document library query
        # is MariaDB-only SQL and answers 503 on the SQLite stand-in; favicon is not served
        if resp.status >= 400 and "/api/graph" not in resp.url and "/api/documents" not in resp.url and "favicon" not in resp.url:
            problems.append(f"{role_label}: HTTP {resp.status} {resp.url}")
    page.on("response", _resp)
    page.goto(URL)
    page.select_option("#role", label=role_label)
    page.fill("#username-field", user)
    page.fill("#password-field", pw)
    page.click("#login-form button[type=submit]")
    page.wait_for_selector("#main-application:not(.hidden)", timeout=8000)
    return page


def goto(page, name):
    page.click(f'.nav-btn[data-page="{name}"]')
    page.wait_for_timeout(600)


with sync_playwright() as pw_:
    browser = pw_.chromium.launch(executable_path=CHROME, headless=True, args=["--no-sandbox"])
    print("=== UI smoke: Secretariat ===")
    p = new_page(browser, "BAC Secretariat", "t_secretariat", PW["sec"])
    goto(p, "app")
    p.wait_for_selector("#app-body tr td.font-mono", timeout=5000)
    ok("APP page lists the lines", "APP-UI-1" in p.inner_text("#app-body") and "APP-UI-2" in p.inner_text("#app-body"), repr(p.inner_text("#app-body"))[:400])
    ok("Secretariat sees New APP line and a Submit button for a Draft", p.is_visible("text=New APP line") and "submit" in p.inner_text("#app-body").lower())
    p.click("text=New APP line"); p.wait_for_selector("#a-code")
    p.fill("#a-code", "APP-UI-3"); p.fill("#a-title", "Created from the dialog"); p.fill("#a-unit", "Engineering"); p.fill("#a-abc", "75000")
    p.click("#modal-confirm"); p.wait_for_timeout(900)
    ok("a new APP line is saved from the dialog", "APP-UI-3" in p.inner_text("#app-body"), p.inner_text("#app-body")[:200])
    goto(p, "procurement")
    p.wait_for_timeout(500)
    ok("the encoding form offers the approved APP line", "APP-UI-1" in p.inner_html("#form-app"))
    p.select_option("#form-app", index=1)
    ok("choosing it fills and locks the form", p.input_value("#form-title") == "UI smoke project" and p.get_attribute("#form-title", "readonly") is not None)
    goto(p, "suppliers")
    ok("Suppliers page lists the supplier created by a bid", "UI Test Trading" in p.inner_text("#sup-body"))
    p.click("text=Register supplier"); p.wait_for_selector("#s-name")
    p.fill("#s-name", "Smoke Test Hardware"); p.fill("#s-addr", "1 Main St"); p.fill("#s-city", "Santa Rosa"); p.fill("#s-prov", "Laguna")
    p.fill("#s-tin", "999-888-777-000"); p.fill("#s-reps", "Ana Reyes, Owner")
    p.click("#modal-confirm"); p.wait_for_timeout(900)
    ok("a supplier is registered from the dialog", "Smoke Test Hardware" in p.inner_text("#sup-body") and "Ana Reyes" in p.inner_text("#sup-body"), p.inner_text("#sup-body")[:200])
    goto(p, "procurement"); p.wait_for_timeout(800)
    row = p.locator("#ledger-table-body tr", has_text=REFUI).first
    ok("a Record PO action appears for the contracted goods procurement", "record po" in row.inner_text().lower(), row.inner_text()[:200])
    row.locator("text=Record PO").first.click(); p.wait_for_selector("#m-docno")
    p.fill("#m-docno", "PO-UI-1"); p.click("#modal-confirm"); p.wait_for_timeout(1000)
    row = p.locator("#ledger-table-body tr", has_text=REFUI).first
    ok("after the PO the next action is Record Delivery", "record delivery" in row.inner_text().lower(), row.inner_text()[:200])
    row.locator("text=Record Delivery").first.click(); p.wait_for_selector("#m-deliv")
    p.fill("#m-accept", d(0)); p.click("#modal-confirm"); p.wait_for_timeout(1000)
    row = p.locator("#ledger-table-body tr", has_text=REFUI).first
    ok("after acceptance no further action is offered", "record delivery" not in row.inner_text().lower() and "record po" not in row.inner_text().lower())
    goto(p, "reports")
    ok("Reports page has the GPPB PMR card", p.is_visible("text=PMR in the GPPB Form"))
    with p.expect_download() as dl:
        p.click("text=Excel (GPPB form)")
    ok("the GPPB PMR downloads", dl.value.suggested_filename.startswith("PMR_GPPB"), dl.value.suggested_filename)
    p.reload(); p.wait_for_selector("#main-application:not(.hidden)", timeout=8000)
    ok("a refresh keeps the user on the Reports page", p.is_visible("#page-reports"))
    p.context.close()

    print("=== UI smoke: BAC Member ===")
    p = new_page(browser, "BAC Member", "t_member", PW["mem"])
    goto(p, "app")
    ok("BAC Member sees Approve / Reject on a Submitted line only", "approve" in p.inner_text("#app-body").lower())
    ok("BAC Member has no New APP line button", not p.is_visible("text=New APP line"))
    goto(p, "suppliers")
    ok("BAC Member sees the TIN masked", "999-888-777" not in p.inner_text("#sup-body"), p.inner_text("#sup-body")[:300])
    ok("BAC Member cannot register a supplier from the page", not p.is_visible("text=Register supplier"))
    p.context.close()

    print("=== UI smoke: Super Admin ===")
    p = new_page(browser, "Super Admin", "t_admin", PW["admin"])
    goto(p, "admin")
    ok("Backup panel is shown with the encryption status", p.is_visible("#backup-panel") and "encryption" in p.inner_text("#backup-pii").lower(), p.inner_text("#backup-pii"))
    ok("the APP requirement setting is on the page", p.is_visible("#cfg-app"))
    goto(p, "app")
    ok("Super Admin can read the APP but not edit it", not p.is_visible("text=New APP line"))
    p.context.close()
    browser.close()

ok("no page errors or console errors", not problems, "; ".join(problems[:5]))
print(f"\nTOTAL: {sum(checks)}/{len(checks)} passed  (SIMULATED - fake database, headless Chrome)")
sys.exit(0 if all(checks) else 1)
