@echo off
setlocal enabledelayedexpansion
title AI Teaching Platform V6.4.1
REM NOTE: keep this file pure ASCII (no Chinese) so it parses identically
REM under GBK and UTF-8 code pages.
REM
REM Order matters (V5.1 fix): venv -> deps -> deploy\.env -> secret check.
REM The secret check runs with venv\Scripts\python.exe, so it must come AFTER
REM the venv exists. Previously it ran first: on a fresh copy cmd printed
REM "The system cannot find the path specified" and errorlevel 9009 was
REM misreported as "deploy\.env missing".

cd /d "%~dp0" 2>nul
if errorlevel 1 (
    echo [ERROR] Cannot switch to script directory
    pause
    exit /b 1
)

echo ============================================================
echo   AI Teaching Platform V6.4.1 - Backend Launcher
echo ============================================================
echo.

REM Step 1: Check MongoDB (warning only)
echo [INFO] Checking MongoDB Server...
set "MONGO_OK=0"
where mongod >nul 2>&1 && set "MONGO_OK=1"
sc query MongoDB >nul 2>&1 && set "MONGO_OK=1"
if exist "C:\Program Files\MongoDB\Server" (
    for /f "delims=" %%D in ('dir /b "C:\Program Files\MongoDB\Server"') do (
        if exist "C:\Program Files\MongoDB\Server\%%D\bin\mongod.exe" set "MONGO_OK=1"
    )
)
if "!MONGO_OK!"=="1" (
    echo [OK] MongoDB Server detected.
) else (
    echo [WARN] MongoDB not detected locally. Make sure DATABASE_URL in
    echo       deploy\.env points to a running MongoDB instance.
)

REM Step 2: Check Python (only needed when venv must be created)
if exist "%~dp0venv\Scripts\python.exe" goto venv_ok
echo.
echo [INFO] Checking Python...
python -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)" >nul 2>&1
if errorlevel 1 (
    echo [ERROR] Python not found. Install Python 3.11+ from:
    echo        https://www.python.org/downloads/
    echo        and tick "Add Python to PATH", or run install.bat first.
    pause
    exit /b 1
)
python --version 2>&1

REM Step 3: Create venv
echo [INFO] Creating virtual environment...
python -m venv "%~dp0venv"
if errorlevel 1 (
    echo [ERROR] Failed to create venv.
    pause
    exit /b 1
)
echo [OK] venv created.
:venv_ok
set "PY=%~dp0venv\Scripts\python.exe"

REM Step 4: Install dependencies (skipped when fastapi is already present;
REM delete the venv folder to force a full reinstall).
"%PY%" -m pip show fastapi >nul 2>&1
if not errorlevel 1 (
    echo [OK] Dependencies already installed.
    goto deps_ok
)
REM Default mirror is Tsinghua; override with: set PIP_INDEX_URL=https://pypi.org/simple
if not defined PIP_INDEX_URL set "PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple"
echo [INFO] Installing dependencies (mirror: %PIP_INDEX_URL%)
"%PY%" -m pip install --upgrade pip -i "%PIP_INDEX_URL%"
if errorlevel 1 echo [WARN] pip upgrade failed, continuing with current version...
"%PY%" -m pip install --timeout 300 --retries 3 -r "%~dp0backend\requirements.txt" -i "%PIP_INDEX_URL%"
if errorlevel 1 (
    echo [ERROR] Failed to install dependencies. Check your network.
    pause
    exit /b 1
)
echo [OK] Dependencies ready.
:deps_ok

REM Step 5: deploy\.env (auto-created from template on first run)
if not exist "%~dp0deploy" mkdir "%~dp0deploy"
if not exist "%~dp0deploy\certs" mkdir "%~dp0deploy\certs"
if not exist "%~dp0logs" mkdir "%~dp0logs"
set "ENV_NEW=0"
if exist "%~dp0deploy\.env" goto env_exists
if not exist "%~dp0backend\.env.example" (
    echo [ERROR] backend\.env.example not found - the package is incomplete.
    pause
    exit /b 1
)
echo [INFO] First run: copying backend\.env.example to deploy\.env
copy /y "%~dp0backend\.env.example" "%~dp0deploy\.env" >nul
set "ENV_NEW=1"
:env_exists

REM Step 6: Secret pre-check. Auto-generates SECRET_KEY / SANDBOX_AUTH /
REM MONGO_ROOT_PASSWORD / ADMIN_PASSWORD; MASTER_API_KEY must be filled by hand.
REM Exit codes: 0 ok, 1 MASTER_API_KEY placeholder, 2 .env missing.
"%PY%" "%~dp0backend\ensure_env_secrets.py" --sync-admin --allow-unconfigured-upstream
set "SECRETS_RC=!errorlevel!"
if "!SECRETS_RC!"=="2" (
    echo [ERROR] deploy\.env could not be created or read.
    pause
    exit /b 1
)
if not "!SECRETS_RC!"=="0" (
    echo [ERROR] Secret pre-check failed (exit code !SECRETS_RC!^). See output above.
    pause
    exit /b 1
)
if "!ENV_NEW!"=="1" echo [INFO] Admin password saved to deploy\admin_credentials.txt

REM Step 7: Worker count (same rule as utils.deployment_worker_count):
REM COLLAB_MODE=single (default/empty) -> 1; otherwise WEB_CONCURRENCY (1..16, default 4).
set "WORKERS=1"
set "COLLAB_MODE="
set "WEB_CONCURRENCY="
for /f "tokens=1* delims=#" %%a in ('type "%~dp0deploy\.env" ^| findstr /b /c:"COLLAB_MODE="') do for /f "tokens=2 delims== " %%b in ("%%a") do set "COLLAB_MODE=%%b"
for /f "tokens=1* delims=#" %%a in ('type "%~dp0deploy\.env" ^| findstr /b /c:"WEB_CONCURRENCY="') do for /f "tokens=2 delims== " %%b in ("%%a") do set "WEB_CONCURRENCY=%%b"
if "!COLLAB_MODE!"=="" set "COLLAB_MODE=single"
if /i not "!COLLAB_MODE!"=="single" (
    set "WORKERS=4"
    echo !WEB_CONCURRENCY!| findstr /r "^[1-9][0-9]*$" >nul
    if not errorlevel 1 set "WORKERS=!WEB_CONCURRENCY!"
    if !WORKERS! GTR 16 set "WORKERS=16"
)
echo [INFO] COLLAB_MODE=!COLLAB_MODE! WEB_CONCURRENCY=!WEB_CONCURRENCY! -^> workers=!WORKERS!

REM Step 8: Port check
netstat -ano | findstr ":8000 " | findstr "LISTENING" >nul 2>&1
if not errorlevel 1 (
    echo [WARN] Port 8000 is already in use - the service may already be running.
    echo        Stop the Windows service or the other window first.
    %SystemRoot%\System32\timeout.exe /t 8 /nobreak >nul
    exit /b 1
)

echo.
echo ============================================================
echo   Starting server on http://127.0.0.1:8000
echo   Press Ctrl+C to stop
echo ============================================================
echo [INFO] Sandbox: in-process protection; OS-level isolation requires the
echo        NSSM service (install-service.bat).
echo.

cd /d "%~dp0backend" 2>nul
if errorlevel 1 (
    echo [ERROR] backend\ directory not found at %~dp0backend
    pause
    exit /b 1
)

"%PY%" -m uvicorn main:app --host 0.0.0.0 --port 8000 --workers !WORKERS! --log-level warning

echo.
echo ============================================================
echo   Server stopped (exit code: %ERRORLEVEL%).
echo   Press any key to close this window.
echo ============================================================
pause >nul
