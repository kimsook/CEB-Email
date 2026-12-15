$ErrorActionPreference = 'Stop'
Set-Location (Split-Path -Parent $PSScriptRoot)
if (-not $IsWindows -and $env:OS -ne 'Windows_NT') { throw 'Build Windows executables on Windows.' }
& .\.venv\Scripts\python.exe -m pytest -q
if ($LASTEXITCODE -ne 0) { throw 'Tests failed.' }
& .\.venv\Scripts\python.exe -m compileall -q ceb_emailer
if ($LASTEXITCODE -ne 0) { throw 'Python compilation failed.' }
& .\.venv\Scripts\python.exe -m PyInstaller --noconfirm --clean --windowed --name 'CEB Emailer' --collect-data ceb_emailer --hidden-import keyring.backends.Windows --hidden-import tzdata --collect-data tzdata --exclude-module gi --exclude-module keyring.backends.libsecret --exclude-module keyring.backends.SecretService launcher.py
if ($LASTEXITCODE -ne 0) { throw 'Packaging failed.' }
Copy-Item -Recurse examples 'dist\CEB Emailer\examples' -Force
Copy-Item -Recurse docs 'dist\CEB Emailer\docs' -Force
Copy-Item README.md 'dist\CEB Emailer\README.md' -Force
New-Item -ItemType Directory -Force 'dist\CEB Emailer\scripts' | Out-Null
Copy-Item scripts\register-worker.ps1 'dist\CEB Emailer\scripts\register-worker.ps1' -Force
Copy-Item scripts\unregister-worker.ps1 'dist\CEB Emailer\scripts\unregister-worker.ps1' -Force
Write-Host 'Distribute the entire dist\CEB Emailer folder. Dummy run checks prepared reviews locally without sending; Send now or Schedule authorises real email.'
