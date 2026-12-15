$ErrorActionPreference = 'Stop'
Set-Location (Split-Path -Parent $PSScriptRoot)
py -3.12 -m venv .venv
if ($LASTEXITCODE -ne 0) { throw 'Install Python 3.12 (64 bit) from python.org, including the Python launcher, then rerun this script.' }
& .\.venv\Scripts\python.exe -m pip install --upgrade pip
if ($LASTEXITCODE -ne 0) { throw 'Could not update pip.' }
& .\.venv\Scripts\python.exe -m pip install -c requirements-tested.txt -e '.[dev]'
if ($LASTEXITCODE -ne 0) { throw 'Dependency installation failed.' }
& .\.venv\Scripts\python.exe -m pytest -q
if ($LASTEXITCODE -ne 0) { throw 'Automated checks failed. Do not send emails until resolved.' }
Write-Host 'Setup complete. Double-click Launch CEB Emailer.cmd. Prepare a review and use Dummy run for local checks without sending; Send now or Schedule authorises real email.'
