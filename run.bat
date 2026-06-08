@echo off
cd /d "%~dp0"

where python >nul 2>&1
if errorlevel 1 (
    echo ERROR: python not found on PATH. Install Python 3.10+ and try again.
    pause
    exit /b 1
)

if not exist ".venv" (
    echo Creating virtual environment...
    python -m venv .venv
)

call .venv\Scripts\activate.bat

pip show flask >nul 2>&1
if errorlevel 1 (
    echo Installing dependencies...
    pip install -r requirements.txt
)

echo %* | findstr /i "github-only" >nul
if not errorlevel 1 (
    echo.
    echo [GitHub-only mode] Starting dashboard — no Linear API key required.
    echo Dashboard will be available at http://localhost:5000
    echo Press Ctrl+C to stop.
    echo.
    goto :start
)

if not exist ".env" (
    echo WARNING: .env file not found. Copying .env.example as a starting point.
    copy ".env.example" ".env"
    echo Please edit .env and add your LINEAR_API_KEY for Linear sync, then re-run.
    pause
    exit /b 1
)

echo.
echo Starting PhantomHawk Issues Dashboard...
echo Dashboard will be available at http://localhost:5000
echo Press Ctrl+C to stop.
echo.

:start

python app.py %*

pause
