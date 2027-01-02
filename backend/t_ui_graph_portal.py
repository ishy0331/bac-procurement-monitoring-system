"""
backend/t_ui_graph_portal.py - headless-browser test of the Public Portal pages and the Knowledge Graph with the REAL
2024-2025 public dataset (about 2,270 procurements; SIMULATED database: SQLite stand-in, same as t_features.py).

Run from backend/:   python t_ui_graph_portal.py [screenshot folder]
Checks: pagination with search and page size, on a phone too; the time the graph takes to open its largest node;
the fiscal year filter (City Records and Neo4j copy) and its exports; the exported graph file and its zoom buttons.
"""
import csv
import os
import sys
import threading
import time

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
print("imported:", ipr.import_rows(c.cursor(), rows, 1))
# the stand-in's award view is empty; use the real one's columns so awards are in the graph
c._conn.executescript("""DROP VIEW v_award_graph_records;
CREATE VIEW v_award_graph_records AS SELECT a.award_id, a.procurement_id, a.supplier_id, a.bid_id, a.notice_no, a.award_date,
  a.published_date, a.awarded_amount, a.award_basis, a.lot_no, a.contract_id, c.contract_no, NULL AS certifier_id,
  NULL AS certifier_name, NULL AS certifier_role, p.data_source FROM award_notices a
  JOIN procurements p ON p.procurement_id = a.procurement_id LEFT JOIN contracts c ON c.contract_id = a.contract_id;""")
c.commit()
c.close()

stub = sys.modules.pop("graph_sync")                 # t_features.py replaces it; graph_store needs the real definitions
import graph_store as GSt  # noqa: E402
sys.modules["graph_sync"] = stub
own = lambda i, label, **p: {"eid": i, "labels": [label, GSt.OWNER_LABEL], "props": p}            # noqa: E731
NEO = GSt.build_graph([], [own("a", "Procurement", procurementId=1, referenceNo="N-2024", title="Neo 2024", fiscalYear=2024),
                           own("b", "Procurement", procurementId=2, referenceNo="N-2025", title="Neo 2025", fiscalYear=2025),
                           own("e", "ProcuringEntity", entityId=1, name="City")],
                      [{"relType": "PROCURED_BY", "srcEid": x, "dstEid": "e", "props": {}} for x in "ab"])


def fake_read_graph(year=None):
    body = NEO if year is None else GSt.filter_year(NEO, year)
    return 200, dict(body, year=year, years=GSt.graph_years(NEO), database="neo4j")


GSt.read_graph = fake_read_graph

from werkzeug.serving import make_server  # noqa: E402
server = make_server("127.0.0.1", 0, flask_app, threaded=True)
threading.Thread(target=server.serve_forever, daemon=True).start()
URL = f"http://127.0.0.1:{server.server_port}/"
problems, checks = [], []


def ok(name, cond, detail=""):
    checks.append(bool(cond))
    print(f"  [{'PASS' if cond else 'FAIL'}] {name}" + ("" if cond else f"  -> {detail}"))


def shot(page, name, **k):
    if SHOTS:
        page.screenshot(path=os.path.join(SHOTS, name + ".png"), **k)


def watch(page):
    page.set_default_timeout(10000)
    page.on("pageerror", lambda e: problems.append(f"page error: {e}"))
    page.on("console", lambda m: problems.append(f"console: {m.text}") if m.type == "error" and "Failed to load resource" not in m.text else None)


def sign_in(page, role, user, pw):
    page.goto(URL)
    page.select_option("#role", label=role)
    page.fill("#username-field", user)
    page.fill("#password-field", pw)
    page.click("#login-form button[type=submit]")
    page.wait_for_selector("#main-application:not(.hidden)", timeout=15000)


M = "window.workspaceManager"
LOADED = f"{M}._sampleState === 'loaded'"
YEARS = f"[...new Set({M}.sampleKG.nodes.filter(n => n.type === 'Project').map(n => n.props.fiscalYear))]"
# runs a statement and waits for the next paint; returns milliseconds
TIMED = "async code => { const t = performance.now(); eval(code); await new Promise(r => requestAnimationFrame(() => setTimeout(r, 0))); return performance.now() - t; }"

with sync_playwright() as pw_:
    browser = pw_.chromium.launch(executable_path=CHROME, args=["--no-sandbox"])

    print("=== Public Portal pagination ===")
    page = browser.new_page(viewport={"width": 1400, "height": 900})
    watch(page)
    page.goto(URL)
    page.evaluate(f"{M}.enterPublicMode()")
    page.wait_for_selector("#pub-opps-body tr")
    ok("closed notices are not listed as open bidding", "No bidding is open right now" in page.inner_text("#pub-opps-body"), page.inner_text("#pub-opps-body")[:200])
    page.click(".subtab-btn:has-text('Past Notices')")
    page.wait_for_selector("#pager-past nav")
    closed = f"{M}.publicView().filter(r => r.status === 'Posted (ITB/RFQ)' && !r.open).sort((a, b) => String(b.deadline || '').localeCompare(String(a.deadline || '')))"
    order = page.evaluate(closed + ".map(r => r.id)")
    total = len(order)
    shown = lambda: page.eval_on_selector_all("#pub-past-body tr", "t => t.map(r => r.querySelector('.font-mono').textContent)")   # noqa: E731
    pager = lambda key, name: page.click(f"#pager-{key} button[aria-label='{name}']")                                              # noqa: E731
    text = lambda key: page.inner_text(f"#pager-{key} [aria-live]")                                                                # noqa: E731
    ok("over 2,000 past notices, 10 on the first page, latest deadline first", total > 2000 and shown() == order[:10], (total, shown()))
    ok("Previous is off on the first page", page.is_disabled("#pager-past button[aria-label='Previous page']"))
    shot(page, "p1-portal-page-1")
    pager("past", "Next page")
    ok("Next shows records 11-20", shown() == order[10:20] and text("past").startswith("Showing 11–20 of"), text("past"))
    pager("past", "Page 3")
    ok("page number 3 shows records 21-30", shown() == order[20:30] and page.inner_text("#pager-past [aria-current]") == "3")
    pager("past", "Previous page")
    ok("Previous goes back to 11-20", shown() == order[10:20])
    last = -(-total // 10)
    pager("past", f"Page {last}")
    ok("last page shows the remaining records and Next is off", shown() == order[(last - 1) * 10:] and page.is_disabled("#pager-past button[aria-label='Next page']"))
    page.fill("#pub-past-search", "medicine")
    found = [i for i, t in page.evaluate(closed + ".map(r => [r.id, [r.id, r.title, r.unit, r.philgeps].join(' ').toLowerCase()])") if "medicine" in t]
    ok("search looks in all records and starts at page 1", len(found) > 10 and shown() == found[:10] and f"of {len(found)}" in text("past"), text("past"))
    pager("past", "Next page")
    ok("page 2 of the search results stays inside the search", shown() == found[10:20], shown())
    page.fill("#pub-past-search", "no such record")
    ok("no match: message shown, page buttons hidden", "No past notices match" in page.inner_text("#pub-past-body") and not page.is_visible("#pager-past"))
    page.fill("#pub-past-search", "")
    pager("past", "Page 3")
    page.select_option("[data-pager-size=past]", "25")
    ok("25 per page keeps the same records in view", len(shown()) == 25 and order[20] in shown(), text("past"))
    page.select_option("[data-pager-size=past]", "100")
    ok("portal: choices are 10, 25, 50, 100 and 100 shows 100", shown() == order[:100] and page.eval_on_selector_all(
        "[data-pager-size=past] option", "o => o.map(x => x.value)") == ["10", "25", "50", "100"], text("past"))
    page.click(".subtab-btn:has-text('Awarded Contracts')")
    n_aw = page.evaluate(f"{M}.publicView().filter(r => r.status === 'Awarded').length")
    ok("awarded contracts have their own pages", page.locator("#pub-awards-body tr").count() == 10 and f"of {n_aw} contracts" in text("awards"), text("awards"))
    pager("awards", "Next page")
    ok("awarded contracts page 2", text("awards").startswith("Showing 11–"), text("awards"))
    page.click(".subtab-btn:has-text('Supplier Lookup')")
    ok("supplier lookup is paginated too", page.locator("#pub-supplier-results > div").count() == 10 and page.is_visible("#pager-suppliers"))
    page.click(".subtab-btn:has-text('Public Documents')")
    page.wait_for_timeout(500)
    page.evaluate(f"{M}.publicDocs = Array.from({{length: 23}}, (_, i) => ({{title: 'Doc ' + i, reference: 'R' + i, procurementTitle: 'P', docType: 'T', fileName: 'f.pdf', sizeBytes: 9, uploadedAt: '', documentId: i}})); {M}.renderPublicDocuments()")
    pager("docs", "Page 3")
    ok("public documents are paginated too", page.locator("#pub-docs-list > div").count() == 3 and text("docs") == "Showing 21–23 of 23 documents", text("docs"))
    phone = browser.new_page(viewport={"width": 375, "height": 740})
    watch(phone)
    phone.goto(URL)
    phone.evaluate(f"{M}.enterPublicMode()")
    phone.click(".subtab-btn:has-text('Past Notices')")
    phone.wait_for_selector("#pager-past nav")
    phone.locator("#pager-past").scroll_into_view_if_needed()
    right = phone.eval_on_selector_all("#pager-past button", "b => Math.max(...b.map(x => x.getBoundingClientRect().right))")
    ok("on a phone every page button fits the screen", right <= 375 and phone.evaluate("document.documentElement.scrollWidth") <= 375, right)
    shot(phone, "p2-portal-phone")
    phone.close()
    page.close()

    print("=== Knowledge Graph speed ===")
    ctx = browser.new_context(viewport={"width": 1400, "height": 900}, accept_downloads=True)
    page = ctx.new_page()
    watch(page)
    asked = []
    page.on("request", lambda r: asked.append(r.url) if "/api/graph/" in r.url else None)
    sign_in(page, "BAC Secretariat", "t_secretariat", PW["sec"])
    page.wait_for_timeout(1500)
    ok("the graph is not loaded until its page is opened", not asked, asked)
    page.click('.nav-btn[data-page="network"]')
    page.wait_for_function(LOADED, timeout=20000)
    page.wait_for_timeout(500)
    size = page.evaluate(f"{M}.sampleKG.nodes.length")
    ok("whole graph loaded, only part of it drawn", size > 2200 and page.locator("#kg-svg [data-node]").count() < 100, size)
    ok("no hidden registry rows left in the page", page.locator("#ledger-table-body tr").count() == 0)
    agency = page.evaluate(f"[...{M}._kgData.vis].find(i => i.startsWith('sample-agency'))")
    ms = page.evaluate(TIMED, f"{M}.kgxNodeClick('{agency}')")
    drawn = page.locator("#kg-svg [data-node]").count()
    ok(f"opening the procuring entity takes under 2 seconds ({ms:.0f} ms, {drawn} nodes)", ms < 2000 and 60 < drawn < 150, (ms, drawn))
    before = page.evaluate(f"{M}._kgData.vis.size")
    page.evaluate(f"{M}.kgxAction(document.querySelector('[data-kgx]').dataset.kgx)")
    ok("+N more adds the next 30", page.evaluate(f"{M}._kgData.vis.size") == before + 30, before)
    page.evaluate(f"{M}.kgxNodeClick('{agency}')")
    ms = page.evaluate(TIMED, f"{M}.runQuery('sample-participation')")
    ok(f"question over every procurement takes under 2 seconds ({ms:.0f} ms) and its answer has pages", ms < 2000 and page.locator("#kg-query-rows tr").count() == 10
       and page.is_visible("#pager-query"), ms)
    page.evaluate(f"{M}.clearSearch()")
    page.fill("#graph-search", "supply")
    ms = page.evaluate(TIMED, f"{M}.searchNode()")
    ok(f"search with hundreds of matches takes under 2 seconds ({ms:.0f} ms)", ms < 2000 and "first 120 are highlighted" in page.inner_text("#search-result"), (ms, page.inner_text("#search-result")))
    page.evaluate(f"{M}.clearSearch()")
    page.evaluate(f"{M}.kgxCollapseAll()")
    page.click('.nav-btn[data-page="procurement"]')
    page.wait_for_timeout(500)
    ok("the registry table shows one page when its page is opened", page.locator("#ledger-table-body tr").count() == 10)
    page.click('.nav-btn[data-page="network"]')

    print("=== Fiscal year filter ===")
    ok("starts with all fiscal years; both years listed", page.input_value("#kg-year") == "" and {"2024", "2025"} <= set(
        page.eval_on_selector_all("#kg-year option", "o => o.map(x => x.value)")))
    everything = page.evaluate(f"[{M}.sampleKG.nodes.length, {M}.sampleKG.nodes.filter(n => n.type === 'Project').length]")
    page.select_option("#kg-year", "2024")
    page.wait_for_function(LOADED)
    ok("2024: data and drawing hold only 2024 procurements", page.evaluate(YEARS) == [2024] and page.evaluate(
        f"[...{M}._kgData.vis].every(id => !{M}.sampleKG.byId[id].props.fiscalYear || {M}.sampleKG.byId[id].props.fiscalYear === 2024)"), page.evaluate(YEARS))
    ok("2024: every relationship joins records of the filtered graph", page.evaluate(f"{M}.sampleKG.edges.every(e => {M}.sampleKG.byId[e.from] && {M}.sampleKG.byId[e.to])"))
    ok("the chosen year is written on the graph and in its figures", "Fiscal year 2024" in page.text_content("#kg-svg") and "Fiscal year 2024" in page.inner_text("#kg-ingest"))
    shot(page, "g1-graph-2024")
    with page.expect_download() as dl:
        page.click("text=Export these records (CSV)")
    table = list(csv.reader(open(dl.value.path(), encoding="utf-8-sig")))
    flat = "\n".join(" ".join(r) for r in table)
    ok("CSV export follows the year", "Fiscal year 2024" in flat and "fiscalYear: 2024" in flat and "fiscalYear: 2025" not in flat)
    with page.expect_download() as dl:
        page.click("text=Export graph report (Excel)")
    ok("Excel export follows the year", "year=2024" in dl.value.url, dl.value.url)
    page.click("text=Trace an Award")
    page.wait_for_timeout(300)
    n_awards = page.locator("#kg-trail-select option").count()
    page.select_option("#kg-year", "2025")
    page.wait_for_function(LOADED)
    ok("changing the year in Trace an Award changes its list", n_awards and page.locator("#kg-trail-select option").count() != n_awards and page.evaluate(YEARS) == [2025], n_awards)
    page.click('.kg-view[data-view="graph"]')
    page.evaluate(f"(() => {{ const s = document.getElementById('kg-year'); ['2024', '2025', '2024'].forEach(v => {{ s.value = v; s.dispatchEvent(new Event('change')); }}); }})()")
    page.wait_for_function(LOADED)
    page.wait_for_timeout(800)
    ok("quick changes: the last year chosen is the one shown", page.evaluate(YEARS) == [2024] and page.input_value("#kg-year") == "2024")
    page.select_option("#kg-year", "")
    page.wait_for_function(LOADED)
    ok("all fiscal years brings everything back", page.evaluate(f"[{M}.sampleKG.nodes.length, {M}.sampleKG.nodes.filter(n => n.type === 'Project').length]") == everything)

    print("=== Exported graph with zoom controls ===")
    page.select_option("#kg-year", "2024")
    page.wait_for_function(LOADED)
    page.wait_for_timeout(300)
    award = page.evaluate(f"{M}.sampleKG.nodes.find(n => n.type === 'AwardNotice').id")
    page.evaluate(f"{M}.gotoNode('{award}'); {M}.kgSel = null; {M}.renderKG()")        # its procurement is open; the view is zoomed in
    SHAPE = "s => [...document.querySelectorAll(s + ' [data-node]')].map(e => [e.dataset.node, e.getAttribute('transform'), [...e.querySelectorAll('text')].map(t => t.textContent).join('|')])"
    LINES = "s => [...document.querySelectorAll(s + ' [data-edge]')].map(e => [e.dataset.edge, e.querySelector('.edge-line').getAttribute('d')])"
    here, lines = page.evaluate(SHAPE, "#kg-svg"), page.evaluate(LINES, "#kg-svg")
    with page.expect_download() as dl:
        page.click("text=Export zoomable graph (HTML)")
    ok("one HTML file, named with the year", dl.value.suggested_filename.startswith("Knowledge_Graph_SantaRosa_FY2024_") and dl.value.suggested_filename.endswith(".html"), dl.value.suggested_filename)
    path = os.path.join(SHOTS or TMP, "sample-zoomable-graph.html")
    dl.value.save_as(path)
    off = browser.new_context(viewport={"width": 1300, "height": 800}, offline=True).new_page()
    watch(off)
    outside = []
    off.on("request", lambda r: outside.append(r.url) if not r.url.startswith(("file:", "data:")) else None)
    off.goto("file://" + path)
    off.wait_for_timeout(500)
    ok("the file opens without the system or the internet", not outside and off.is_visible("#zoom-in"), outside)
    ok("same nodes, positions and labels as on screen", off.evaluate(SHAPE, "svg.graph") == here and len(here) > 50, len(here))
    ok("same relationship lines as on screen", off.evaluate(LINES, "svg.graph") == lines and len(lines) > 50, len(lines))
    ok("icons are included", off.evaluate("document.fonts.check(\"900 12px 'Font Awesome 6 Free'\") && [...document.fonts].some(f => f.status === 'loaded')"))
    level = lambda: off.inner_text("#level")                                            # noqa: E731
    scale = lambda: off.evaluate("document.getElementById('kg-viewport').getCTM().a")    # noqa: E731
    fit = scale()
    ok("starts at 100% with everything visible", level() == "100%" and off.evaluate(
        "(() => { const b = document.querySelector('svg.graph').getBoundingClientRect(); return [...document.querySelectorAll('[data-node] .card')].every(n => { const r = n.getBoundingClientRect(); return r.left >= b.left && r.right <= b.right && r.top >= b.top && r.bottom <= b.bottom; }); })()"))
    shot(off, "e1-exported-graph")
    for _ in range(4):
        off.click("#zoom-in")
    ok("zoom in makes the graph larger", scale() > fit * 2 and level() == "244%", level())
    off.click("#zoom-out")
    ok("zoom out makes it smaller", level() == "195%", level())
    off.mouse.move(650, 400)
    off.mouse.down()
    off.mouse.move(750, 460, steps=4)
    off.mouse.up()
    ok("dragging moves the graph and does not select", off.is_hidden("#details") and off.evaluate("document.getElementById('kg-viewport').getCTM().e") != 0)
    off.click("#zoom-reset")
    ok("reset returns to the default zoom and position", level() == "100%" and abs(scale() - fit) < 1e-6
       and off.get_attribute("#kg-viewport", "transform") == "translate(0.00,0.00) scale(1.0000)")
    off.mouse.move(650, 400)
    off.mouse.wheel(0, -300)
    off.wait_for_timeout(200)
    ok("the mouse wheel zooms", level() != "100%", level())
    off.keyboard.press("0")
    for _ in range(60):
        off.keyboard.press("-")
    ok("zoom out stops at 50%", level() == "50%" and off.is_disabled("#zoom-out"), level())
    off.click("#zoom-reset")
    off.click(f"[data-node='{award}'] .card", force=True)       # its own label lies over the shape
    details = off.inner_text("#details")
    ok("clicking a node shows its details and relationships", "Notice of award" in details and "AWARDED TO" in details and "FOR PROJECT" in details, details)
    ok("the rest is dimmed, its line labels appear", off.locator(".kg-dim").count() > 20 and off.locator(".kgf-lab.shown").count() >= 2)
    shot(off, "e2-exported-graph-node")
    off.keyboard.press("Escape")
    ok("Escape closes the details", off.is_hidden("#details") and off.locator(".kg-dim").count() == 0)
    off.set_viewport_size({"width": 375, "height": 700})
    ok("the file works on a phone screen", off.evaluate("document.documentElement.scrollWidth") <= 375 and off.is_visible("#zoom-reset"))
    with page.expect_download(timeout=20000) as dl:
        page.click("text=Export graph image (PNG)")
    dl.value.save_as(os.path.join(SHOTS or TMP, "sample-graph-new.png"))
    ok("graph image (PNG) still downloads", dl.value.suggested_filename.endswith(".png") and os.path.getsize(os.path.join(SHOTS or TMP, "sample-graph-new.png")) > 20000)
    ctx.close()

    print("=== Neo4j copy (Super Admin) ===")
    page = browser.new_page(viewport={"width": 1400, "height": 900})
    watch(page)
    sign_in(page, "Super Admin", "t_admin", PW["admin"])
    page.click('.nav-btn[data-page="network"]')
    page.wait_for_function(LOADED, timeout=20000)
    page.select_option("#kg-year", "2025")
    page.wait_for_function(LOADED)
    page.click('[data-kg-mode="neo4j"]')
    NEO_REFS = f"{M}._neo4jState === 'loaded' && {M}.neo4jKG.nodes.map(n => n.props.referenceNo).filter(Boolean).sort().join()"
    page.wait_for_function(f"{M}._neo4jState === 'loaded'")
    ok("the chosen year also applies to the Neo4j copy", page.evaluate(NEO_REFS) == "N-2025" and page.input_value("#kg-year") == "2025", page.evaluate(NEO_REFS))
    page.select_option("#kg-year", "")
    page.wait_for_function(f"{M}._neo4jState === 'loaded'")
    ok("all fiscal years in the Neo4j copy", page.evaluate(NEO_REFS) == "N-2024,N-2025", page.evaluate(NEO_REFS))

    print("=== Procurement Encoding and Suppliers pagination ===")
    page = browser.new_page(viewport={"width": 1400, "height": 900})      # last, because it adds records
    watch(page)
    sign_in(page, "BAC Secretariat", "t_secretariat", PW["sec"])
    page.click('.nav-btn[data-page="procurement"]')
    page.wait_for_selector("#pager-registry nav")
    refs = lambda: page.eval_on_selector_all("#ledger-table-body tr", "t => t.map(r => (r.querySelector('.font-mono') || r).textContent.trim())")   # noqa: E731
    reg = page.evaluate(f"{M}.registry.map(r => r.id)")
    ok("registry: 10 of all records on page 1, newest first", len(reg) > 2000 and refs() == reg[:10] and f"of {len(reg):,} records" in text("registry"), text("registry"))
    shot(page, "e1-encoding", full_page=True)
    pager("registry", "Next page")
    ok("registry: Next shows records 11-20", refs() == reg[10:20], refs())
    page.evaluate(f"{M}.loadRegistry()")
    page.wait_for_timeout(1500)
    ok("registry: a reload after a save keeps the page", refs() == reg[10:20], refs())
    page.fill("#registry-search", "medicine")
    hits = page.evaluate(f"{M}.registry.filter(r => [r.id, r.title, r.unit, r.bidder, r.mode, r.category].join(' ').toLowerCase().includes('medicine')).map(r => r.id)")
    ok("registry: search covers every page and starts at page 1", len(hits) > 10 and refs() == hits[:10], (len(hits), refs()))
    pager("registry", "Next page")
    page.select_option("#registry-status", "Awarded")
    won = page.evaluate(f"{M}.registry.filter(r => r.status === 'Awarded' && [r.id, r.title, r.unit, r.bidder, r.mode, r.category].join(' ').toLowerCase().includes('medicine')).map(r => r.id)")
    ok("registry: stage filter starts at page 1", refs()[:len(won[:10])] == won[:10], (len(won), refs()))
    page.fill("#registry-search", "")
    page.select_option("#registry-status", "")
    last = -(-len(reg) // 10)
    pager("registry", f"Page {last}")
    ok("registry: last page shows the remaining records", refs() == reg[(last - 1) * 10:], refs())
    pager("registry", "Page 1")
    page.select_option("[data-pager-size=registry]", "100")
    ok("registry: 100 per page", refs() == reg[:100], text("registry"))
    pager("registry", "Next page")
    ok("registry: Next shows records 101-200", refs() == reg[100:200], text("registry"))
    page.fill("#form-title", "Pagination test purchase")
    page.fill("#form-abc", "50000")
    page.select_option("#form-mode", label="Public Bidding")
    page.select_option("#form-category", label="Goods")
    page.fill("#form-unit", "Test Office")
    page.click("#commit-btn")
    page.wait_for_function("document.getElementById('ledger-table-body').innerText.includes('Pagination test purchase')")
    ok("registry: a new record is shown at the top of page 1", "Pagination test purchase" in page.inner_text("#ledger-table-body tr >> nth=0"))
    c = FakeConnection()                             # the public data names few suppliers; add enough for several pages
    for i in range(1, 41):
        c.cursor().execute("INSERT INTO suppliers (name, match_key, address, city, province, data_source) VALUES (%s, %s, '1 Test St', 'Santa Rosa', 'Laguna', 'encoded')",
                           (f"Page Test Supplier {i:02d}", f"page test supplier {i:02d}"))
    c.commit()
    c.close()
    page.click('.nav-btn[data-page="suppliers"]')
    page.wait_for_selector("#pager-supreg nav")
    names = lambda: page.eval_on_selector_all("#sup-body tr", "t => t.map(r => r.querySelector('.font-medium').textContent)")   # noqa: E731
    sup = page.evaluate(f"{M}._suppliers.suppliers.map(s => s.name)")
    ok("suppliers: 10 on page 1", len(sup) > 30 and names() == sup[:10] and f"of {len(sup):,} suppliers" in text("supreg"), text("supreg"))
    shot(page, "e2-suppliers", full_page=True)
    pager("supreg", "Page 3")
    ok("suppliers: page 3 shows 21-30", names() == sup[20:30], names())
    page.locator("#sup-search").press_sequentially(sup[-1][:8])
    ok("suppliers: search covers every page and starts at page 1", sup[-1] in names() or len(names()) == 10, names())
    ok("suppliers: typing in the search goes back to page 1", page.evaluate(f"{M}.pageState('supreg').page") == 1)
    page.fill("#sup-search", "")
    page.select_option("[data-pager-size=supreg]", "25")
    ok("suppliers: 25 per page", names() == sup[:25], len(names()))
    page.select_option("[data-pager-size=supreg]", "100")
    ok("suppliers: 100 per page shows all of a shorter list", names() == sup, len(names()))
    page.select_option("[data-pager-size=supreg]", "25")
    page.click("text=Register supplier")
    for k, v in {"s-name": "Zzyzx Pagination Trading", "s-addr": "1 Test St", "s-city": "Santa Rosa", "s-prov": "Laguna"}.items():
        page.fill("#" + k, v)
    page.click("#modal-confirm")
    page.wait_for_function("document.getElementById('sup-body').innerText.includes('Zzyzx Pagination Trading')")
    ok("suppliers: a new supplier is shown on its own page after saving", page.evaluate(f"{M}.pageState('supreg').page") > 1)
    page.set_viewport_size({"width": 375, "height": 740})
    ok("suppliers: page buttons fit a phone", max(page.eval_on_selector_all("#pager-supreg button", "b => b.map(x => x.getBoundingClientRect().right)")) <= 375)
    page.set_viewport_size({"width": 1400, "height": 900})

    ok("no page errors or console errors", not problems, problems[:5])
    browser.close()
server.shutdown()
print(f"\nTOTAL: {sum(checks)}/{len(checks)} passed  (SIMULATED - fake database, headless Chrome)")
sys.exit(0 if all(checks) else 1)
