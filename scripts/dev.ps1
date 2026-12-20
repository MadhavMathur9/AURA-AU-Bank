# Starts the local stack in demo mode (offline, synthetic corpus).
# Usage: .\scripts\dev.ps1            -> migrate, seed demo corpus, run API on :8000
#        .\scripts\dev.ps1 -NoSeed    -> skip seeding
param([switch]$NoSeed)
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root
$py = Join-Path $root ".venv\Scripts\python.exe"

docker compose up -d
# Demo-mode crawler config: never canonicalise to the real au.bank.in host.
$env:CRAWL_SEED_URL = "http://127.0.0.1:8765/"
$env:CRAWL_ALLOWED_HOSTS = "127.0.0.1:8765"
$env:CANONICAL_HOST = "127.0.0.1:8765"

& $py scripts\migrate.py
if (-not $NoSeed) { & $py scripts\seed_demo.py }

# Demo site must be served for admin re-index / manual crawl from the API.
$demo = Start-Process -FilePath $py -ArgumentList "scripts\serve_demo_site.py --port 8765" -PassThru -WindowStyle Hidden
try {
    & $py -m uvicorn app.main:app --app-dir backend --host 127.0.0.1 --port 8000
} finally {
    Stop-Process -Id $demo.Id -ErrorAction SilentlyContinue
}
