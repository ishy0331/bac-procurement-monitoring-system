"""
backend/t_ui_bac_feedback.py - headless-browser check of the BAC feedback changes (2026-12-04). SIMULATED data.

Run from backend/:   python t_ui_bac_feedback.py     Needs the same as t_ui_smoke.py (playwright + Chrome).

Checks, through the page:
  * goods awarded without a contract: the action is "Record Contract / PO"; the dialog defaults to
    "The Purchase Order serves as the contract"; saving it moves the record straight to "Record Delivery";
  * the Project details timeline shows the PO as the contract, the Notice to Proceed, delivery and acceptance steps,
    and the PhilGEPS posting of the Notice of Award (with a "Record" link for the Secretariat);
  * a BAC Member (no NTP button) can now SEE the Notice to Proceed in the timeline;
  * no page or console errors.
Saves screenshots to backend/ui_shots/ for the defense slides.
"""
import os
import sys
import threading

HERE = os.path.dirname(os.path.abspath(__file__))
src = open(os.path.join(HERE, "t_features.py"), encoding="utf-8").read()
setup = src[:src.index('print("=== W. Procurement workflow ===")')]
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
SHOTS = os.path.join(HERE, "ui_shots")
os.makedirs(SHOTS, exist_ok=True)


def to_award(title, category, pg_ref, supplier, noa, extra=None):
    r = sec.post("/api/procurements", headers=H, json={"title": title, "abc": "200000", "unit": "GSO",
                 "mode": "Public Bidding", "category": category})
    ref = r.get_json()["procurement"]["id"]
    sec.post(f"/api/procurements/{ref}/notice", headers=H, json={"noticeType": "ITB", "philgepsRef": pg_ref,
             "publishedDate": d(-30), "deadline": d(-9)})
    sec.post(f"/api/procurements/{ref}/bids", headers=H, json={"bids": [{"supplier": supplier, "amount": "190000"}]})
    bid = sec.get(f"/api/procurements/{ref}/workflow").get_json()["bids"][0]["bidId"]
    mem.post(f"/api/procurements/{ref}/resolution", headers=H, json={"resolutionNo": "BAC-" + noa, "recommendation": "SCRB",
             "recommendedBidId": bid, "postQualificationDone": True, "resolutionDate": d(-6)})
    sec.post(f"/api/procurements/{ref}/award", headers=H, json=dict({"noaNo": noa, "awardDate": d(-3)}, **(extra or {})))
    return ref


REF_GOODS = to_award("Office chairs (PO as contract)", "Goods", "12687001", "Feedback Office Supply", "NOA-FB-1")
REF_WORKS = to_award("Drainage repair (NTP)", "Infrastructure", "12687002", "Feedback Builders", "NOA-FB-2",
                     {"contractNo": "CON-FB-2", "contractDate": d(-2), "philgepsPostedDate": d(-2)})
sec.post(f"/api/procurements/{REF_WORKS}/implementation", headers=H, json={"docNo": "NTP-FB-2", "docDate": d(-1)})

from werkzeug.serving import make_server  # noqa: E402
server = make_server("127.0.0.1", 0, flask_app, threaded=True)
URL = f"http://127.0.0.1:{server.server_port}/"
threading.Thread(target=server.serve_forever, daemon=True).start()

problems, checks = [], []


def ok(name, cond, detail=""):
    checks.append(bool(cond))
    print(f"  [{'PASS' if cond else 'FAIL'}] {name}" + ("" if cond else f"  -> {detail}"))


def new_page(browser, role_label, user, pw):
    ctx = browser.new_context(viewport={"width": 1400, "height": 900})
    page = ctx.new_page()
    page.on("pageerror", lambda e: problems.append(f"{role_label} page error: {e}"))
    page.on("console", lambda m: problems.append(f"{role_label} console: {m.text}")
            if m.type == "error" and "Failed to load resource" not in m.text else None)
    page.on("response", lambda resp: problems.append(f"{role_label}: HTTP {resp.status} {resp.url}")
            if resp.status >= 400 and "/api/graph" not in resp.url and "/api/documents" not in resp.url
            and "favicon" not in resp.url else None)
    page.goto(URL)
    page.select_option("#role", label=role_label)
    page.fill("#username-field", user)
    page.fill("#password-field", pw)
    page.click("#login-form button[type=submit]")
    page.wait_for_selector("#main-application:not(.hidden)", timeout=8000)
    page.click('.nav-btn[data-page="procurement"]')
    page.wait_for_timeout(900)
    return page


def details(page, ref):
    page.evaluate("ref => window.workspaceManager.openProjectDetails(ref)", ref)
    page.wait_for_selector("#pd-flow >> text=Recorded steps", timeout=5000)
    return page.inner_text("#pd-flow")


with sync_playwright() as pw_:
    browser = pw_.chromium.launch(executable_path=CHROME, headless=True, args=["--no-sandbox"])
    print("=== Secretariat ===")
    p = new_page(browser, "BAC Secretariat", "t_secretariat", PW["sec"])
    row = p.locator("#ledger-table-body tr", has_text=REF_GOODS).first
    ok("goods without a contract: the action is 'Record Contract / PO'", "record contract / po" in row.inner_text().lower(), row.inner_text()[:200])
    row.locator("text=Record Contract / PO").first.click()
    p.wait_for_selector("#m-cno")
    ok("the dialog defaults to 'The Purchase Order serves as the contract'",
       p.is_checked('input[name="m-cform"][value="PO"]') and p.inner_text("#modal-confirm") == "Save Purchase Order")
    p.screenshot(path=os.path.join(SHOTS, "1_po_serves_as_contract_dialog.png"))
    p.check('input[name="m-cform"][value="contract"]')
    ok("switching to 'separate contract' relabels the fields and button",
       p.inner_text("#modal-confirm") == "Save Contract" and "contract no." in p.inner_text("#modal-body").lower()
       and p.get_attribute("#m-cno", "data-field") == "contractNo", (p.inner_text("#modal-confirm"), p.inner_text("#modal-body")[-200:]))
    p.check('input[name="m-cform"][value="PO"]')
    p.fill("#m-cno", "PO-FB-1")
    p.click("#modal-confirm"); p.wait_for_timeout(1200)
    row = p.locator("#ledger-table-body tr", has_text=REF_GOODS).first
    ok("after saving, the next action is 'Record Delivery'", "record delivery" in row.inner_text().lower(), row.inner_text()[:200])
    flow = details(p, REF_GOODS)
    ok("timeline: 'the Purchase Order serves as the contract'", "the Purchase Order serves as the contract" in flow, flow)
    ok("timeline: no separate 'Purchase Order issued' step for it", "Purchase Order issued" not in flow, flow)
    ok("timeline: delivery and acceptance steps are listed", "Not yet delivered" in flow and "Inspection and acceptance not yet recorded" in flow, flow)
    ok("timeline: NOA PhilGEPS posting 'Not recorded' with a Record link", "Posted on PhilGEPS: Not recorded" in flow
       and p.is_visible("#pd-flow >> text=Record"), flow)
    p.evaluate("document.querySelector('#pd-flow').scrollIntoView({block: 'end'})")
    p.screenshot(path=os.path.join(SHOTS, "2_timeline_po_as_contract.png"))
    p.click("#pd-flow >> button:has-text('Record')")
    p.wait_for_selector("#m-pgdate")
    p.click("#modal-confirm"); p.wait_for_timeout(1200)
    flow = details(p, REF_GOODS)
    ok("the PhilGEPS posting date is recorded from the timeline", f"Posted on PhilGEPS: {d(0)}" in flow, flow)
    p.keyboard.press("Escape")
    p.context.close()

    print("=== BAC Member ===")
    p = new_page(browser, "BAC Member", "t_member", PW["mem"])
    flow = details(p, REF_WORKS)
    ok("a BAC Member sees the Notice to Proceed in the timeline", "Notice to Proceed issued" in flow and "NTP-FB-2" in flow, flow)
    ok("...and the next steps (completion, acceptance)", "Not yet completed" in flow and "Inspection and acceptance not yet recorded" in flow, flow)
    ok("...and the NOA PhilGEPS posting date, with no Record link for a member", f"Posted on PhilGEPS: {d(-2)}" in flow
       and not p.is_visible("#pd-flow >> button:has-text('Record')"), flow)
    p.evaluate("document.querySelector('#pd-flow').scrollIntoView({block: 'end'})")
    p.screenshot(path=os.path.join(SHOTS, "3_member_sees_ntp.png"))
    p.context.close()
    browser.close()

ok("no page errors or console errors", not problems, "; ".join(problems[:5]))
print(f"\nTOTAL: {sum(checks)}/{len(checks)} passed  (SIMULATED - fake database, headless Chrome)")
sys.exit(0 if all(checks) else 1)
