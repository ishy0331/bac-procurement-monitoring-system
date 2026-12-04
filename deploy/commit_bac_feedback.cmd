@echo off
REM Double-click: commit the Dec 2 fixes and the Dec 4 BAC feedback changes (branch phase3) and push to GitHub.
cd /d "%~dp0.."
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0commit_bac_feedback.ps1"
echo.
pause
