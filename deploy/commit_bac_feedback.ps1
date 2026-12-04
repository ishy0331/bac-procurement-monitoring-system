# deploy/commit_bac_feedback.ps1 - commit the Dec 2 fixes and the Dec 4 BAC feedback changes, then push (branch phase3).
#
# Double-click deploy\commit_bac_feedback.cmd, or run from the project folder in PowerShell:
#     .\deploy\commit_bac_feedback.ps1
#
# Stages everything .gitignore allows (never backend\config.py, deploy\local_env.ps1, uploads\, backups\,
# backup-*\ folders). Stops if a password file would be committed. Shows the files, commits, pushes.

$ErrorActionPreference = "Stop"
Set-Location (Split-Path -Parent $PSScriptRoot)

if (-not (Get-Command git -ErrorAction SilentlyContinue)) {
    Write-Host "Git is not installed or not on PATH." -ForegroundColor Red; exit 1
}
$branch = (git rev-parse --abbrev-ref HEAD).Trim()
if ($branch -ne "phase3") {
    Write-Host "You are on branch '$branch', not 'phase3'. Stopped. Nothing was committed." -ForegroundColor Yellow; exit 1
}

git add -A
$staged = git diff --cached --name-only
if (-not $staged) { Write-Host "Nothing to commit - everything is already committed." -ForegroundColor Green; exit 0 }
$secret = $staged | Where-Object { $_ -eq "backend/config.py" -or $_ -eq "deploy/local_env.ps1" -or $_ -like "backups/*" -or $_ -like "uploads/*" }
if ($secret) {
    git reset -q
    Write-Host "STOPPED: $($secret -join ', ') would be committed. Nothing was committed." -ForegroundColor Red; exit 1
}
Write-Host "Files to commit ($(@($staged).Count)):" -ForegroundColor Cyan
$staged | ForEach-Object { Write-Host "  $_" }

$msgFile = Join-Path $env:TEMP "bacpms_commit_msg.txt"
@"
BAC feedback: PO as contract for goods, NTP visibility, PhilGEPS posting records

Changes from the BAC user testing (2026-12-04):
- Goods: the Purchase Order can serve as the contract ("Record Contract /
  PO", default option). Saved as the contract under the PO's number and
  date; refused for works/consulting or when a contract exists.
- Project details timeline now shows the Notice to Proceed / Purchase
  Order, delivery or completion, and inspection and acceptance, for
  BAC Members too (the NTP was hidden before).
- PhilGEPS: a reference number already recorded on another posting is
  refused (prevents double posting); the date the Notice of Award was
  posted on PhilGEPS can be recorded with the award or later
  (POST /api/procurements/<ref>/philgeps-award).
- Tests: t_features.py section T (233/233), new t_ui_bac_feedback.py
  (13/13); simulated (SQLite stand-in).

Also includes the 2026-12-02 fixes not committed before: public
documents only for published records, City-time database sessions
(documents_api.py, auth.py, db.py, t_audit_fixes.py), supplier
consistency fixes (suppliers_api.py, workflow_api.py, public_registry.py,
check_supplier_consistency.py, t_suppliers_consistency.py).

Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>
Claude-Session: https://claude.ai/code/session_01WQpgTwMADh9PDXRH8TDP3M
"@ | Set-Content -Path $msgFile -Encoding ASCII

git commit -q -F $msgFile
Remove-Item $msgFile -ErrorAction SilentlyContinue
Write-Host "`nCommitted:" -ForegroundColor Green
git log -1 --oneline

git push origin phase3
if ($LASTEXITCODE -eq 0) { Write-Host "Pushed to GitHub (phase3)." -ForegroundColor Green }
else { Write-Host "Push failed. The commit is saved on this laptop; run 'git push origin phase3' later." -ForegroundColor Yellow }
