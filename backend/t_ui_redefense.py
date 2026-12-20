"""
backend/t_ui_redefense.py - headless-browser test of the redefense screens with the REAL 2024-2025 public dataset
(SIMULATED database: SQLite stand-in, same as t_features.py).

Run from backend/:   python t_ui_redefense.py [screenshot folder]
Loads data/santa_rosa_philgeps_2024_2025.xlsx with import_public_records.import_rows, then checks: dashboard year
filter and tabs, clickable indicators, supplier profile, export filters, Excel downloads, graph image export.
"""
import os
import sys
import threading

HERE = os.path.dirname(os.path.abspath(__file__))
SHOTS = sys.argv[1] if len(sys.argv) > 1 else None
src = open(os.path.join(HERE, "t_features.py"), encoding="utf-8").read()
exec(compile(src[:src.index('print("=== W. Procurement workflow ===")')], "t_features_setup", "exec"))

try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("SKIPPED: playwright is not installed (pip install playwright)")
    sys.exit(0)
CHROME = os.environ.get("CHROME_PATH", "/usr/bin/google-chrome")
if not os.path.exists(CHROME):
    print("SKIPPED: Chrome not found at", CHROME, "(set CHROME_PATH)")
    sys.exit(0)

import import_public_records as ipr  # noqa: E402
rows = ipr.read_workbook(os.path.join(HERE, "..", "data", "santa_rosa_philgeps_2024_2025.xlsx"))
c = FakeConnection()
stats = ipr.import_rows(c.cursor(), rows, 1)
c.commit()
c.close()
print("imported:", stats)

from werkzeug.serving import make_server  # noqa: E402
server = make_server("127.0.0.1", 0, flask_app, threaded=True)
threading.Thread(target=server.serve_forever, daemon=True).start()
URL = f"http://127.0.0.1:{server.server_port}/"
problems, checks = [], []


def ok(name, cond, detail=""):
    checks.append(bool(cond))
    print(f"  [{'PASS' if cond else 'FAIL'}] {name}" + ("" if cond else f"  -> {detail}"))


def shot(page, name):
    if SHOTS:
        page.screenshot(path=os.path.join(SHOTS, name + ".png"))


with sync_playwright() as pw_:
    browser = pw_.chromium.launch(executable_path=CHROME, args=["--no-sandbox"])
    ctx = browser.new_context(viewport={"width": 1400, "height": 900}, accept_downloads=True)
    page = ctx.new_page()
    page.on("pageerror", lambda e: problems.append(f"page error: {e}"))
    page.on("console", lambda m: problems.append(f"console: {m.text}") if m.type == "error" and "Failed to load resource" not in m.text else None)
    page.goto(URL)
    page.select_option("#role", label="BAC Secretariat")
    page.fill("#username-field", "t_secretariat")
    page.fill("#password-field", PW["sec"])
    page.click("#login-form button[type=submit]")
    page.wait_for_selector("#main-application:not(.hidden)", timeout=15000)
    page.wait_for_timeout(2500)

    print("=== Dashboard ===")
    opts = page.eval_on_selector_all("#dash-year option", "els => els.map(e => e.value)")
    ok("year filter lists 2024 and 2025", "2024" in opts and "2025" in opts, opts)
    shot(page, "1-dashboard-all-years")
    page.select_option("#dash-year", "2025")
    page.wait_for_timeout(1500)
    ok("year filter applied", "Fiscal year 2025" in page.inner_text("#dash-fy"), page.inner_text("#dash-fy"))
    ok("only one dashboard panel visible", page.eval_on_selector_all(".dash-panel:not(.hidden)", "e => e.length") == 1)
    shot(page, "2-dashboard-2025-for-review")
    for tab in ("progress", "suppliers", "records"):
        page.click(f'[data-dash-tab="{tab}"]')
        page.wait_for_timeout(300)
        ok(f"tab {tab} shows its panel", page.is_visible(f'[data-dash-panel="{tab}"]'))
        shot(page, f"3-dashboard-tab-{tab}")
    page.select_option("#dash-year", "")
    page.wait_for_timeout(1500)
    page.click('[data-dash-tab="review"]')
    n_flags = page.eval_on_selector_all("#dash-flags button", "e => e.length")
    ok("indicators are buttons", n_flags > 0, n_flags)
    if n_flags:
        page.click("#dash-flags button >> nth=0")
        page.wait_for_timeout(1500)
        body = page.inner_text("#modal-body") if page.query_selector("#modal-body") else page.inner_text("body")
        ok("clicking an indicator opens full details with the reason", "Why this is for review" in body or "Supplier profile" in page.inner_text("body"), body[:200])
        shot(page, "4-indicator-details")
        page.keyboard.press("Escape")
        page.wait_for_timeout(400)

    print("=== Supplier profile ===")
    page.click('[data-dash-tab="suppliers"]')
    page.wait_for_timeout(300)
    page.click("#dash-suppliers [role=button] >> nth=0")
    page.wait_for_timeout(1500)
    txt = page.inner_text("body")
    ok("supplier profile opens from the dashboard", "awards won" in txt.lower() and "win rate" in txt.lower(), txt[:200])
    shot(page, "5-supplier-profile")
    with page.expect_download() as dl:
        page.click("#sp-export")
    ok("supplier profile Excel downloads", dl.value.suggested_filename.startswith("Supplier_Profile_"), dl.value.suggested_filename)
    page.keyboard.press("Escape")
    page.wait_for_timeout(400)

    print("=== Reports ===")
    page.click('.nav-btn[data-page="reports"]')
    page.wait_for_timeout(1500)
    years = page.eval_on_selector_all("#rf-year option", "els => els.map(e => e.value)")
    ok("report filters loaded", "2025" in years, years)
    page.select_option("#rf-year", "2024")
    page.fill("#rf-supplier", "KOUSEF")
    shot(page, "6-reports-filters")
    with page.expect_download() as dl:
        page.click("text=Excel (formatted) >> nth=0")
    path = dl.value.path()
    from openpyxl import load_workbook
    wb = load_workbook(open(path, "rb"))
    t = " ".join(str(c.value) for ws in wb for r in ws.iter_rows() for c in r if c.value is not None)
    ok("supplier summary Excel filtered (KOUSEF, 2024)", "KOUSEF" in t and "MELOSA" not in t and "Year: 2024" in t, t[:200])
    dl.value.save_as(os.path.join(SHOTS or "/tmp", "sample-supplier-summary.xlsx"))
    page.fill("#rf-supplier", "")
    page.select_option("#rf-year", "2025")
    with page.expect_download() as dl:
        page.click("#page-reports button:has-text(\"Excel\") >> nth=0")
    dl.value.save_as(os.path.join(SHOTS or "/tmp", "sample-pmr-2025.xlsx"))
    ok("PMR Excel downloads", dl.value.suggested_filename.startswith("PMR_SantaRosa_"), dl.value.suggested_filename)

    print("=== Knowledge graph ===")
    page.click('.nav-btn[data-page="network"]')
    page.wait_for_timeout(4000)
    shot(page, "7-knowledge-graph")
    if page.query_selector("text=Export graph image (PNG)"):
        with page.expect_download(timeout=20000) as dl:
            page.click("text=Export graph image (PNG)")
        dl.value.save_as(os.path.join(SHOTS or "/tmp", "sample-graph.png"))
        ok("graph image (PNG) downloads", dl.value.suggested_filename.endswith(".png"))
    else:
        ok("graph export buttons visible", False, "button not found")

    ok("no page errors or console errors", not problems, problems[:5])
    browser.close()
server.shutdown()
print(f"\nTOTAL: {sum(checks)}/{len(checks)} passed  (SIMULATED - fake database, headless Chrome)")
sys.exit(0 if all(checks) else 1)
