@echo off
cd /d "%~dp0"
if not exist ".venv\Scripts\pythonw.exe" (
  echo Run scripts\setup-windows.ps1 first. See README.md.
  pause
  exit /b 1
)
start "CEB Emailer" ".venv\Scripts\pythonw.exe" -m ceb_emailer
