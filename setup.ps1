# BizBot Studio installer for Windows (PowerShell).
# Checks what's needed, ASKS before installing anything, and keeps everything in .\.venv.
#   powershell -ExecutionPolicy Bypass -File setup.ps1
param([switch]$Yes)
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot
function Say($m) { Write-Host "> $m" -ForegroundColor Cyan }
function Ok($m)  { Write-Host "OK $m" -ForegroundColor Green }
function Fail($m, $hint) { Write-Host "`nX $m" -ForegroundColor Red; Write-Host "  $hint`n"; exit 1 }
function Ask($q) { if ($Yes) { return $true }; (Read-Host "  $q [y/N]") -match '^[Yy]$' }

function Find-Python {
  foreach ($c in @("py -3.13", "py -3.12", "py -3.11", "python")) {
    try {
      $exe, $arg = $c.Split(" ", 2)
      $v = & $exe $arg -c "import sys;print(int(sys.version_info>=(3,11)))" 2>$null
      if ($v -eq "1") { return $c }
    } catch {}
  }
  return $null
}

Say "Checking Python..."
$py = Find-Python
if (-not $py) {
  Say "Python 3.11 or newer is needed and wasn't found."
  if (Get-Command winget -ErrorAction SilentlyContinue) {
    Write-Host "  This will run:  winget install -e --id Python.Python.3.13"
    if (-not (Ask "Install Python now?")) { Fail "Python wasn't installed." "Install Python 3.11+ from https://www.python.org/downloads/ and run this again." }
    winget install -e --id Python.Python.3.13 --accept-package-agreements --accept-source-agreements
    $env:Path = [Environment]::GetEnvironmentVariable("Path","Machine") + ";" + [Environment]::GetEnvironmentVariable("Path","User")
    $py = Find-Python
    if (-not $py) { Fail "Python is installed but not visible yet." "Close this window, open a new PowerShell and run setup.ps1 again." }
  } else { Fail "winget isn't available." "Install Python 3.11+ from https://www.python.org/downloads/ (tick 'Add to PATH'), then run this again." }
}
$exe, $arg = $py.Split(" ", 2)
Ok ("Using " + (& $exe $arg --version))

if (-not (Test-Path .venv)) { Say "Creating a private environment in .venv..."; & $exe $arg -m venv .venv }
$vpy = ".\.venv\Scripts\python.exe"
Say "Installing BizBot's packages..."
& $vpy -m pip install --disable-pip-version-check -q --upgrade pip | Out-Null
& $vpy -m pip install --disable-pip-version-check -q -r requirements.txt
if ($LASTEXITCODE -ne 0) { Fail "Some packages didn't install." "Check your internet connection and run this again." }
Ok "Packages installed"

if (-not (Test-Path .env)) {
  $r = { & $vpy -c "import secrets;print(secrets.token_urlsafe(24))" }
  "BIZBOT_SECRET=$(& $r)`nBIZBOT_ADMIN_TOKEN=$(& $r)`nBIZBOT_PLATFORM_TOKEN=$(& $r)" | Set-Content .env
}
Ok "Settings in .env (keep this file private)"
Write-Host "`nStart BizBot with:"
Write-Host '  Get-Content .env | % { $k,$v = $_ -split "=",2; Set-Item "env:$k" $v }; .\.venv\Scripts\uvicorn bizbot.app:app --port 8000'
Write-Host "  then open http://localhost:8000"
