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
    pause
    exit /b 1
  )
)

%PYEXE% scan_now.py %*
echo.
echo Scan finished. Press any key to close...
pause >nul
