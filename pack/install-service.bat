@echo off
setlocal enabledelayedexpansion
REM ============================================================
REM AI Teaching Platform V6.4.1 - Service Registration (auto mode)
REM Usage:
REM   Right-click -> Run as administrator (normal user path)
REM   install-service.bat /skipcheck   (automation/forensics, skips admin check)
REM Notes:
REM   - nssm.exe is used from this folder (no PATH requirement)
REM   - Reinstall on existing service is automatic (Y without prompt)
REM   - Every failure reason is written to logs\install-service.log
REM ============================================================
cd /d "%~dp0"
if not exist "logs" mkdir "logs"

if /i "%~1"=="/skipcheck" goto skip_admin
net session >nul 2>&1
if not "%errorlevel%"=="0" (
    echo [%date% %time%] ERROR: not running as administrator>> logs\install-service.log
    echo [ERROR] Please run this script as Administrator.
    echo         Right-click -^> Run as administrator.
    %SystemRoot%\System32\timeout.exe /t 5 /nobreak >nul
    exit /b 1
)
:skip_admin

REM ---- Check nssm (use the one next to this script, full path) ----
set "NSSM=%~dp0nssm.exe"
if not exist "%NSSM%" (
    echo [%date% %time%] ERROR: nssm.exe missing>> logs\install-service.log
    echo [ERROR] nssm.exe not found in current directory.
    %SystemRoot%\System32\timeout.exe /t 5 /nobreak >nul
    exit /b 1
)
REM ---- Check venv ----
if not exist "venv\Scripts\python.exe" (
    echo [%date% %time%] ERROR: venv missing>> logs\install-service.log
    echo [ERROR] Virtual environment not found. Please run install.bat first.
    %SystemRoot%\System32\timeout.exe /t 5 /nobreak >nul
    exit /b 1
)

echo ============================================================
echo   AI Teaching Platform V6.4.1 - Service Registration
echo ============================================================
echo.
REM ---- IMPORTANT: run as LocalSystem (NSSM default) ----
REM Do NOT set ObjectName for this service (and do not use the "Log on" tab):
REM NSSM runs services as LocalSystem by default, which is the ONLY source of
REM SeAssignPrimaryTokenPrivilege required for OS-level sandbox isolation
REM (low-privilege account for student code). Running under a regular local
REM admin account degrades the sandbox to in-process protection only.
REM This script intentionally passes no ObjectName, keeping the NSSM default.

REM ---- Read COLLAB_MODE / WEB_CONCURRENCY from deploy\.env (workers) ----
set "WORKERS=1"
set "COLLAB_MODE="
set "WEB_CONCURRENCY="
if exist "deploy\.env" (
    for /f "usebackq tokens=1,* delims==" %%A in ("deploy\.env") do (
        set "K=%%A"
        set "V=%%B"
        for /f "tokens=1 delims=# " %%C in ("!V!") do set "V=%%C"
        if /i "!K!"=="COLLAB_MODE" set "COLLAB_MODE=!V!"
        if /i "!K!"=="WEB_CONCURRENCY" set "WEB_CONCURRENCY=!V!"
    )
)
if "!COLLAB_MODE!"=="" set "COLLAB_MODE=single"
if /i "!COLLAB_MODE!"=="single" (
    set "WORKERS=1"
) else (
    set "WORKERS=4"
    echo !WEB_CONCURRENCY!| findstr /r "^[1-9][0-9]*$" >nul
    if not errorlevel 1 set "WORKERS=!WEB_CONCURRENCY!"
    if !WORKERS! GTR 16 set "WORKERS=16"
)
echo [INFO] COLLAB_MODE=!COLLAB_MODE! WEB_CONCURRENCY=!WEB_CONCURRENCY! -^> workers=!WORKERS!

REM ---- Initialize identity secrets; upstream API key may be configured later ----
echo [INFO] Pre-flight: initializing deploy\.env secrets (idempotent)...
"venv\Scripts\python.exe" "backend\ensure_env_secrets.py" --sync-admin --allow-unconfigured-upstream
if errorlevel 2 (
    echo [%date% %time%] Secret initialization failed rc=2>> logs\install-service.log
    echo [ERROR] Secret initialization failed. Run install.bat first.
    %SystemRoot%\System32\timeout.exe /t 5 /nobreak >nul
    exit /b 1
)
if errorlevel 1 (
    echo [ERROR] Secret initialization failed. Check the output above.
    %SystemRoot%\System32\timeout.exe /t 15 /nobreak >nul
    exit /b 1
)
echo.

REM ---- Provision OS sandbox; display progress and keep a separate UTF-8 log ----
echo [INFO] Initializing sandbox permissions. This may take several minutes.
echo [INFO] Progress log: %CD%\logs\sandbox-setup.log
"venv\Scripts\python.exe" -u "backend\provision_windows_sandbox.py"
if errorlevel 1 (
    echo [%date% %time%] ERROR: sandbox provisioning failed>> logs\install-service.log
    echo [ERROR] Sandbox provisioning failed. See logs\sandbox-setup.log.
    echo [ERROR] Service was NOT registered. Do not ignore this error.
    %SystemRoot%\System32\timeout.exe /t 15 /nobreak >nul
    exit /b 3
)

REM ---- Remove old instance (automatic, no prompt) ----
sc query AI-Teaching-Backend >nul 2>&1
if not errorlevel 1060 (
    echo [INFO] Service AI-Teaching-Backend already exists, reinstalling...
    "%NSSM%" stop AI-Teaching-Backend >nul 2>&1
    "%NSSM%" remove AI-Teaching-Backend confirm >nul 2>&1
)

REM ---- Install service ----
echo [INFO] Registering service AI-Teaching-Backend...
"%NSSM%" install AI-Teaching-Backend "%CD%\venv\Scripts\python.exe" "-m uvicorn main:app --host 0.0.0.0 --port 8000 --workers %WORKERS%"
if errorlevel 1 (
    echo [%date% %time%] ERROR: nssm install failed rc=%errorlevel%>> logs\install-service.log
    echo [ERROR] Service registration FAILED: nssm install errorlevel %errorlevel%.
    echo        Check: admin rights, antivirus, service name conflict.
    %SystemRoot%\System32\timeout.exe /t 5 /nobreak >nul
    exit /b 1
)

"%NSSM%" set AI-Teaching-Backend AppDirectory "%CD%\backend"
"%NSSM%" set AI-Teaching-Backend DisplayName "AI Teaching Platform Backend"
"%NSSM%" set AI-Teaching-Backend Description "AI Teaching Platform V6.4.1 - Multi-model AI Teaching Platform. Copyright (c) 2026 YINJUN"
"%NSSM%" set AI-Teaching-Backend Start SERVICE_AUTO_START
"%NSSM%" set AI-Teaching-Backend AppStdout "%CD%\logs\stdout.log"
"%NSSM%" set AI-Teaching-Backend AppStderr "%CD%\logs\stderr.log"
set "INI=0"
"%NSSM%" set AI-Teaching-Backend AppRotateFiles 1 | findstr /b /c:"Set" >nul && set "INI=1"
"%NSSM%" set AI-Teaching-Backend AppRotateBytes 5242880 >nul
"%NSSM%" set AI-Teaching-Backend AppRotateOnline 1 >nul
"%NSSM%" set AI-Teaching-Backend AppExit Default Restart >nul
"%NSSM%" set AI-Teaching-Backend AppRestartDelay 5000 >nul

netsh advfirewall firewall add rule name="AI Teaching Platform Backend" dir=in action=allow protocol=TCP localport=8000 >nul 2>&1
if errorlevel 1 echo [WARN] Firewall rule setup failed (may already exist or need admin rights).
echo [INFO] NSSM log rotation configured (5MB).
echo [OK] Service registered.

echo [INFO] Starting service...
"%NSSM%" start AI-Teaching-Backend
echo [INFO] Waiting for backend HTTP health check...
for /l %%I in (1,1,15) do (
    "venv\Scripts\python.exe" -c "import json,urllib.request; r=urllib.request.urlopen('http://127.0.0.1:8000/api/health',timeout=2); assert json.load(r).get('status') == 'ok'" >nul 2>&1
    if not errorlevel 1 goto service_healthy
    echo [INFO] Backend not ready yet, check %%I/15...
    %SystemRoot%\System32\timeout.exe /t 2 /nobreak >nul
)
echo [ERROR] Backend health check failed. Check logs\stderr.log / logs\app.log.
echo [%date% %time%] ERROR: backend health check failed>> logs\install-service.log
%SystemRoot%\System32\timeout.exe /t 15 /nobreak >nul
exit /b 1

:service_healthy
echo [OK] Backend is healthy. Visit: http://127.0.0.1:8000
echo [%date% %time%] registration OK, HTTP health OK>> logs\install-service.log
echo.
echo Registration finished. Window closes in 8 seconds...
%SystemRoot%\System32\timeout.exe /t 8 /nobreak >nul
exit /b 0
