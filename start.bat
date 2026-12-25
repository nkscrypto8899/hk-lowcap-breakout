@echo off
setlocal
cd /d "%~dp0backend"
if errorlevel 1 (
  echo [ERROR] Cannot find backend folder.
  pause
  exit /b 1
)

where python >nul 2>nul
if %errorlevel%==0 (
  set "PYEXE=python"
) else (
  where py >nul 2>nul
  if %errorlevel%==0 (
    set "PYEXE=py -3"
  ) else (
    echo [ERROR] Python not found. Please install Python 3.10+ and add it to PATH.
    echo.
    pause
    exit /b 1
  )
)

echo Starting HK Low-Cap Breakout Screener (free data mode)...
echo URL: http://127.0.0.1:8000
echo First load may take a few seconds (importing pandas/FastAPI).
echo Browser will open automatically when server is ready.
echo If browser does not open, visit: http://127.0.0.1:8000
echo.

REM Open browser after server is ready (max 30s)
start "" /min powershell -NoProfile -ExecutionPolicy Bypass -Command "for($i=0;$i -lt 30;$i++){ Start-Sleep -Seconds 1; try { $r = Invoke-WebRequest -UseBasicParsing -Uri 'http://127.0.0.1:8000/api/health' -TimeoutSec 2; if($r.StatusCode -eq 200){ Start-Process 'http://127.0.0.1:8000/'; exit } } catch {} }"

%PYEXE% -m uvicorn app:app --host 127.0.0.1 --port 8000
echo.
echo Server stopped. Press any key to close...
pause >nul
