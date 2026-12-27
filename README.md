# BAC Procurement Monitoring System

Knowledge Graph-Based Procurement Monitoring and Supplier Visualization System for Santa Rosa City.

A Flask backend serves a single-page frontend (`proctest19.html`). MariaDB is the authoritative database; Neo4j holds a synchronized copy of the procurement graph for visualization.

## Requirements

| Component | Development version |
|---|---|
| Windows | 10/11 |
| Python | 3.14.5 |
| MariaDB | 13.0.2 (12.3 LTS recommended for deployment) |
| Neo4j | 2026.10.1 (via Neo4j Desktop 2) |
| HeidiSQL (optional, DB admin) | 12.22 |

Python packages are pinned in `requirements.txt`.

Tailwind CSS and Font Awesome are served from the local `vendor/` folder (download once with `deploy\get_vendor_assets.ps1`), so the pages work without an internet connection.

## Setup (PowerShell)

1. **Clone and enter the project**
   ```powershell
   git clone https://github.com/ishy0331/bac-procurement-monitoring-system.git
   cd bac-procurement-monitoring-system
   ```

2. **Create and activate the virtual environment**
   ```powershell
   python -m venv .venv
   .\.venv\Scripts\Activate.ps1
   pip install -r requirements.txt
   ```
   If PowerShell says running scripts is disabled, run once:
   `Set-ExecutionPolicy -Scope CurrentUser -ExecutionPolicy RemoteSigned`

3. **Create the database**
   In MariaDB (e.g. HeidiSQL), create `procurement_db_frontend_test` and run the schema `schema_proposal_v4.sql` on it.

4. **Create `backend/config.py`**
   ```powershell
   copy backend\config.example.py backend\config.py
   ```
   Fill in the MariaDB port, user and password, and a new `SECRET_KEY`:
   ```powershell
   python -c "import secrets; print(secrets.token_hex(32))"
   ```

5. **Load the fictional sample data** (optional)
   ```powershell
   python backend\seed.py --dry-run     # test only, saves nothing
   python backend\seed.py               # insert sample data
   ```
   The script prints temporary passwords for the 3 demo accounts. They must be changed at first sign-in.

6. **Set the Neo4j environment variables** (needed only for the knowledge graph sync)
   ```powershell
   $env:NEO4J_URI = "neo4j://127.0.0.1:7687"
   $env:NEO4J_USERNAME = "neo4j"
   $env:NEO4J_PASSWORD = "your-neo4j-password"
   $env:NEO4J_DATABASE = "neo4j"
   ```
   These last only for the current PowerShell window. Without them the app still runs; the graph sync reports "not configured".

7. **Install document management** (once; creates the table `procurement_documents`)
   ```powershell
   python backend\migrate_documents.py
   ```
   It asks for a MariaDB account that may create tables (normally `root`). Uploaded files are stored in the
   `uploads\` folder (or `UPLOAD_DIR` in config.py); back it up together with the database.

8. **Check the database (read-only)**
   ```powershell
   python backend\check_phase2_db.py
   python backend\check_phase3_prereqs.py
   ```

9. **Run the app**
   ```powershell
   python backend\app.py
   ```
   Open http://127.0.0.1:5000 (development server; for deployment see DEPLOYMENT.md). The app refuses to start if it is not connected to `procurement_db_frontend_test`.

## Tests

The graph tests use simulated databases and never touch MariaDB or Neo4j:
```powershell
cd backend
python t_graph_sync.py
python t_graph_store.py
python t_auth_crud_graph.py     # forgot password, procurement CRUD, encoded records -> knowledge graph
python t_features.py            # workflow steps, dashboard, accounts, settings, documents, Excel PMR
#   (needs: pip install openpyxl for the last Excel check; if it is missing the TOTAL line says
#    "SKIPPED: 1 optional check" and counts one fewer - install it to see the full total)
```

## Main modules

| File | What it does |
|---|---|
| `auth.py` | sign-in, sessions, password change, forgot password |
| `procurement_api.py` | create / edit / archive / restore procurement records |
| `workflow_api.py` | post ITB/RFQ, record bids, BAC resolution, Notice of Award, contract |
| `dashboard_api.py` | dashboard figures computed from the database |
| `admin_api.py` | Super Admin: user accounts and system settings |
| `documents_api.py` | document upload, download and public documents |
| `reports_api.py`, `xlsx_writer.py` | PMR as an Excel workbook (the PDF is printed from the browser) |
| `graph_api.py`, `graph_sync.py`, `graph_autosync.py`, `graph_store.py` | knowledge graph (MariaDB to Neo4j) |

## Knowledge graph updates

Records saved in the Procurement Encoding tab (`data_source = 'encoded'`) are part of the knowledge
graph together with the sample records. After every create, edit, archive or restore the server
copies MariaDB into Neo4j automatically (`backend/graph_autosync.py`); the page shows
"Added to the knowledge graph" when it is done. If Neo4j is stopped, the record is still saved in
MariaDB and the server keeps retrying until Neo4j is back; a catch-up sync also runs at every server
start. Super Admin: `GET /api/graph/neo4j/autosync` shows whether the graph is up to date.

## Forgot password

**Forgot password?** on the sign-in page sends a request to the Super Admin (no e-mail server is
needed). In **System Administration -> Password Resets** the Super Admin issues a one-time temporary
password (shown once, stored only as a hash) and gives it to the user, who must choose a new password
right after signing in with it. Every step is recorded in the activity log.

**If the Super Admin forgets their own password** (or the account may be compromised), nobody inside the
system can reset it. Run this on the server computer, in the project folder:

```powershell
python backend\reset_admin_password.py <super-admin-username>
```

It prints a one-time temporary password, clears any lock and logs the reset. Only someone with access to
the server and `backend\config.py` can run it.

## Deployment

See [DEPLOYMENT.md](DEPLOYMENT.md): Waitress server, dedicated database user, office-network access, optional Cloudflare Tunnel, backups and troubleshooting.

## Branches

- `main`: Phase 2 (authentication and access control).
- `phase3`: procurement editing, archive management, activity log export, sample City knowledge graph, Neo4j sync.


## Manuscript features added 2026-12-01 (APP, Notice to Proceed / PO, suppliers, backups, encryption, GPPB PMR)

Install the new package and upgrade the database once:

```
pip install -r requirements.txt
python backend/field_crypto.py genkey        # prints a key; KEEP A COPY OFF THE SERVER (see below)
python backend/migrate_round5.py             # asks for the MariaDB root password; safe to run again
```

| Feature | Where | Who |
|---|---|---|
| Annual Procurement Plan: encode, submit, approve or reject, cancel; a procurement is started from an approved line | page "Annual Procurement Plan" | Secretariat encodes, BAC Member decides, Super Admin reads |
| Switch "Require an approved APP line" on | Super Admin, System Configuration | Super Admin |
| Notice to Proceed (works, consulting) or Purchase Order (goods) after the contract, then delivery/completion and inspection and acceptance | Procurement registry, action button of an Awarded record | Secretariat |
| Supplier registration (TIN encrypted, masked for BAC Members) | page "Suppliers" | Secretariat registers, BAC Member and Super Admin read |
| Backups (database + uploaded documents in one .zip, checked, downloadable) | Super Admin, "Backup & Data Protection"; or `python backend/backup.py` | Super Admin |
| PMR in the GPPB form (Goods and Services, Infrastructure sheets) | Reports & Exports | all staff |

**Encryption of personal data.** The TIN of a supplier and the e-mail of a staff account are stored encrypted (Fernet, AES with
an integrity check) when a key is configured: set the environment variable `BAC_FIELD_KEY` for the server process (preferred), or
`FIELD_ENCRYPTION_KEY` in `backend/config.py`. Run `migrate_round5.py` again after setting the key to encrypt the values already
stored. Without the key the encrypted fields cannot be read and a database backup is useless for them, so keep a copy of the key
off the server. Passwords were already stored only as hashes. Database files and backups are NOT encrypted as a whole.

**Backups.** Folder: `backups` next to the project (set `BACKUP_DIR` / `BACKUP_KEEP` in config.py; the newest 14 are kept).
Schedule `python backend/backup.py` daily (Linux: `0 2 * * * cd ~/bac && .venv/bin/python backend/backup.py`) and copy the newest
.zip off the server. Restoring replaces live data, so it is a manual step on a test copy first: see RESTORE.txt inside each
backup. The account in config.py needs SELECT on all tables, SHOW VIEW and LOCK TABLES for the dump to be complete.

**Not covered by the simulated tests:** the real MariaDB dump and restore, and the migration against the real schema. Check them
on the server (take a backup, restore it on a scratch database, run `migrate_round5.py`).

## Redefense changes (2026-12-20)

Panel requests: real data from previous years, clickable indicators, a cleaner dashboard, export filters, formatted
exports with the official header, export from the dashboard and the knowledge graph, and a detailed supplier summary.

**Real data (PhilGEPS open data).** `data/santa_rosa_philgeps_2024_2025.xlsx` holds 2,270 City of Santa Rosa, Laguna
procurement notices from the PhilGEPS Open Data quarterly datasets (2024 Q1 to 2025 Q4, procuring entity
"CITY OF SANTA ROSA, LAGUNA"); 23 of them show the awardee and contract amount. Load them once (back up first):

    python backend\import_public_records.py data\santa_rosa_philgeps_2024_2025.xlsx --dry-run
    python backend\import_public_records.py data\santa_rosa_philgeps_2024_2025.xlsx

They are saved with `data_source = 'public'` and reference numbers `PG-<PhilGEPS bid ref>`. The first run adds
'public' to the `data_source` ENUM of `procurements` and `suppliers`. Awarded notices get the awardee as the rank-1
bid at the contract amount; losing bids are not public, so none are invented. Notices without a posted award stay
"Posted (ITB/RFQ)" so the Secretariat can complete them from the BAC's files; they get no follow-up alerts and are not
counted as "open for bidding" or as to-dos. Re-running skips notices already imported.

**Screens.** Dashboard: year filter, four tabs (For Review, Progress & Timeliness, Suppliers & Awards, Records to
Complete), "Export dashboard" (Excel); each indicator for review opens the project's full details with the reason, or
the supplier profile. Suppliers: "Profile" button (totals, per year, awards, bids, co-bidders, indicators; Excel
export). Reports: export filters (year, supplier, mode, class, status) used by the PMR CSV/Excel/PDF, the supplier
summary and the graph report. Knowledge Graph: export the graph as shown (PNG) or as a report (Excel).

**Exports.** Excel reports (`backend/report_xlsx.py`) carry "Republic of the Philippines / Province of Laguna /
CITY OF SANTA ROSA / BIDS AND AWARDS COMMITTEE", the report title, date, filters used, a maroon header row, borders,
peso format, a TOTAL row, "Prepared by / Noted by" lines, A4 landscape fit-to-width, and page numbers. Put the city
seal at `vendor/images/city-seal.png` to show it on the reports. New endpoints: `/api/reports/suppliers.xlsx`,
`/api/reports/dashboard.xlsx`, `/api/reports/graph.xlsx`, `/api/reports/filter-options`,
`/api/suppliers/<id>/profile` and `/profile.xlsx`; `/api/dashboard?year=`.

Tests: `python t_redefense.py` (51 checks) and `python t_ui_redefense.py` (headless Chrome, with the real dataset).

## Public Portal pages and Knowledge Graph speed (Dec 2026)

**Public Portal.** Each of the four tabs shows 10 records per page (25 or 50 can be chosen) with Previous, Next and
page numbers. Searching looks through every record and returns to page 1.

**Knowledge Graph: Fiscal Year.** The Fiscal Year list (or "All fiscal years") applies to the City Records graph, the
Neo4j copy, search, the quick questions, Trace an Award and the graph exports. It is the procurement's own
`fiscal_year`. `/api/graph/sample?year=2024` and `/api/graph/neo4j?year=2024` return only that year's nodes and
relationships; without `year` they return everything, as before. The graph CSV on the Reports page has all years.

**Knowledge Graph: large data.** The graph loads when its page is opened. A node with many connections opens a limited
number at a time; its "+N more" node opens the next ones. Large lists are sent compressed (gzip).

**Export zoomable graph (HTML).** Saves the graph as shown in one file that opens in any browser without internet:
zoom in, zoom out, Reset, drag to move, and click a node or line for its details. PNG, Excel and CSV are still there.

Tests: `python t_ui_graph_portal.py` (53 checks, headless Chrome, with the real dataset).

## Usability fixes (2026-12-27)

Run once after updating, with the MariaDB root password (back up the database first; safe to run again):

```
python backend/migrate_goods_ntp.py          # creates the table goods_notices_to_proceed
```

| Fix | Where |
|---|---|
| Award documents per project: Notice of Award, Contract / Purchase Order and Notice to Proceed, on record or missing, with filters, search and Excel | Dashboard, "Records to Complete" (`document_checklist.py`) |
| Notice to Proceed for goods | Procurement registry, "more actions" menu, or the project details |
| Imported and encoded records of one supplier are shown as one supplier (nothing is merged in the database; different TINs stay apart) | Suppliers, supplier profile, dashboard (`supplier_groups.py`) |
| Awards by lot are added up (savings, contract value, public portal, PMR) | Dashboard, Public Portal, GPPB PMR |
| Closed notices are under "Past Notices" | Public Portal |
| Year choice; failed biddings in their own section; savings only for awarded projects | Reports, PMR in the GPPB form |
| "Re-post" after a failed bidding; the failed bidding stays in the project's history | Procurement registry |
| "Correct entry": change a saved value with a reason; old value, new value and reason go to the activity log | "More actions" menu or the project details (`corrections_api.py`). Secretariat: all steps except the resolution. BAC Member: the resolution number and date |

The knowledge graph still shows a supplier's imported and encoded records as separate nodes.

Tests: `python t_round2_fixes.py` (64 checks, with the real dataset; the screen checks need headless Chrome).
