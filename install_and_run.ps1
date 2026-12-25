# Install dependencies and start (free data mode, no Futu/OpenD)
$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location (Join-Path $Root "backend")

$py = $null
if (Get-Command python -ErrorAction SilentlyContinue) { $py = "python" }
elseif (Get-Command py -ErrorAction SilentlyContinue) { $py = "py" }
if (-not $py) { throw "Python not found. Please install Python 3.10+ and add it to PATH." }

& $py -m pip install -r requirements.txt
Write-Host "Starting: http://127.0.0.1:8000 (first load may take a few seconds)" -ForegroundColor Cyan
Start-Job -ScriptBlock {
  for ($i=0; $i -lt 30; $i++) {
    Start-Sleep -Seconds 1
    try { $r = Invoke-WebRequest -UseBasicParsing -Uri 'http://127.0.0.1:8000/api/health' -TimeoutSec 2; if ($r.StatusCode -eq 200) { Start-Process 'http://127.0.0.1:8000/'; break } } catch {}
  }
} | Out-Null
& $py -m uvicorn app:app --host 127.0.0.1 --port 8000
