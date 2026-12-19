@echo off
setlocal enabledelayedexpansion

cd /d "%~dp0"

REM 终审十五批：-q 静默模式（供 NSIS 安装器自动调用）——跳过全部 pause
set "AITP_QUIET="
if /i "%1"=="-q" set "AITP_QUIET=1"
if errorlevel 1 (
    echo [ERROR] Cannot switch to script directory
    if not "%AITP_QUIET%"=="1" pause
    exit /b 1
)

REM Check for backend\requirements.txt either in current dir (production)
REM or parent dir (development from pack\)
if exist "backend\requirements.txt" (
    set "INSTALL_ROOT=."
) else if exist "..\backend\requirements.txt" (
    cd /d ".."
    set "INSTALL_ROOT=."
) else (
    echo [ERROR] Cannot find backend\requirements.txt at "%~dp0" or its parent.
    echo        Make sure you are running this script from the installation directory.
    if not "%AITP_QUIET%"=="1" pause
    exit /b 1
)

echo ============================================================
echo   AI Teaching Platform V6.4.1 - 安装脚本
echo   Copyright (c) 2026 YINJUN
echo ============================================================
echo.

REM Step 1: Check Python
echo [INFO] Checking Python...
python -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)" >nul 2>&1
if errorlevel 1 (
    echo [ERROR] Python not found. Please install Python 3.11+ from:
    echo        https://www.python.org/downloads/
    echo        Make sure to check "Add Python to PATH" during installation.
    if not "%AITP_QUIET%"=="1" pause
    exit /b 1
)
python --version 2>&1
echo [OK] Python detected.
echo.

REM Step 2: Check MongoDB (optional warning)
echo [INFO] Checking MongoDB...
set "MONGO_OK=0"
where mongod >nul 2>&1 && set "MONGO_OK=1"
sc query MongoDB >nul 2>&1 && set "MONGO_OK=1"
REM 终审修复（P2）：版本目录探测不再硬编码 8.2/8.0/7.0（与 start.bat 同步）——
REM MongoDB 9.x 等新版本安装后不再误报 WARN
if exist "C:\Program Files\MongoDB\Server" (
    for /f "delims=" %%D in ('dir /b "C:\Program Files\MongoDB\Server"') do (
        if exist "C:\Program Files\MongoDB\Server\%%D\bin\mongod.exe" set "MONGO_OK=1"
    )
)
if "!MONGO_OK!"=="1" (
    echo [OK] MongoDB Server detected.
) else (
    echo [WARN] MongoDB not detected locally.
    echo        Make sure DATABASE_URL in deploy\.env points to a running MongoDB instance.
    echo        Download MongoDB: https://www.mongodb.com/try/download/community
)
echo.

REM Step 3: Create venv if missing
if not exist "venv\Scripts\python.exe" (
    echo [INFO] Creating virtual environment...
    python -m venv venv
    if errorlevel 1 (
        echo [ERROR] Failed to create venv.
        if not "%AITP_QUIET%"=="1" pause
        exit /b 1
    )
    echo [OK] venv created.
) else (
    echo [INFO] venv already exists.
)
echo.

REM Step 4: Install dependencies
REM 终审七批（P3）：pip 源支持 PIP_INDEX_URL 覆盖——与 start.bat / setup.sh 一致。
REM 原为硬编码清华镜像，非中国大陆网络环境不可达且无从改写。改用官方源示例：
REM   set PIP_INDEX_URL=https://pypi.org/simple
if not defined PIP_INDEX_URL set PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple
echo [INFO] Installing dependencies (mirror: %PIP_INDEX_URL%)
"venv\Scripts\python.exe" -m pip install --upgrade pip -i "%PIP_INDEX_URL%"
if errorlevel 1 (
    echo [WARN] pip upgrade failed, continuing with current version...
)
"venv\Scripts\python.exe" -m pip install --timeout 300 --retries 3 -r backend\requirements.txt -i "%PIP_INDEX_URL%"
REM 修复：pip 安装失败此前仅 WARN 继续，用户误以为装好、启动时才报错；
REM 现失败立即报错退出（exit /b 1），提示手动安装命令
if errorlevel 1 (
    echo [ERROR] 依赖安装失败！请检查网络连接。
    echo        手动安装命令：venv\Scripts\python.exe -m pip install -r backend\requirements.txt
    if not "%AITP_QUIET%"=="1" pause
    exit /b 1
)
echo [OK] Dependencies installed.
echo.

REM Step 5: Create deploy directory and .env
if not exist "deploy" mkdir deploy
if not exist "deploy\certs" mkdir "deploy\certs"
if not exist "deploy\certs\README.md" (
    >"deploy\certs\README.md" echo Put HTTPS certificates here when using `docker-compose.https.yml`:
    >>"deploy\certs\README.md" echo.
    >>"deploy\certs\README.md" echo - `fullchain.pem`
    >>"deploy\certs\README.md" echo - `privkey.pem`
    >>"deploy\certs\README.md" echo.
    >>"deploy\certs\README.md" echo For LAN HTTPS with an IP address, the certificate must include that IP in SAN.
)
if not exist "deploy\.env" (
    echo [INFO] Creating deploy\.env from template...
    copy /y "backend\.env.example" "deploy\.env" >nul
    echo [OK] deploy\.env created.
) else (
    echo [INFO] deploy\.env already exists.
)
icacls "deploy\.env" /inheritance:r /grant:r "%USERNAME%:(R,W)" "SYSTEM:(R,W)" "*S-1-5-32-544:(R,W)" /remove Everyone /remove Users >nul 2>&1
if errorlevel 1 (
    echo [WARN] Failed to restrict deploy\.env permissions. Please run manually:
    echo        icacls "deploy\.env" /inheritance:r /grant:r "%USERNAME%:^(R,W^)" "SYSTEM:^(R,W^)" "*S-1-5-32-544:^(R,W^)" /remove Everyone /remove Users
) else (
    echo [OK] deploy\.env permissions restricted (current user + SYSTEM + Administrators).
)
echo.

REM 终审十四批：V4.4.8 起启动安全检查拒绝模板占位符（防零配置以公开已知
REM 口令启动生产）——直接复制 .env.example 后启动服务必然报「安全检查失败」。
REM 此处自动填充可生成的密钥（SECRET_KEY / SANDBOX_AUTH / MONGO_ROOT_PASSWORD
REM / ADMIN_PASSWORD），MASTER_API_KEY 必须人工填写（脚本只提示不编造）。
echo [INFO] Initializing deploy\.env secrets (SECRET_KEY / ADMIN_PASSWORD / ...)...
"venv\Scripts\python.exe" "backend\ensure_env_secrets.py" --sync-admin --allow-unconfigured-upstream
echo.
echo [INFO] The generated admin password is saved to deploy\admin_credentials.txt
echo        (current user + SYSTEM only). Copy it now; change it after first login
echo        via System Settings -^> Account Settings.
echo.
if errorlevel 2 (
    echo [ERROR] Secret initialization failed. Please check the output above.
    if not "%AITP_QUIET%"=="1" pause
    exit /b 1
)
if errorlevel 1 (
    echo [ERROR] Identity secret initialization failed. Check the output above.
    if not "%AITP_QUIET%"=="1" pause
    exit /b 1
)
echo [OK] Identity secrets initialized. Upstream API keys may be set later in the admin UI.
echo.

REM Step 6: Create logs directory
if not exist "logs" mkdir logs
echo [OK] logs directory created.
echo.

echo ============================================================
echo   Installation Complete!
echo ============================================================
echo.
echo   Next steps:
echo   1. Secrets were generated automatically (SECRET_KEY / ADMIN_PASSWORD /
echo      SANDBOX_AUTH / MONGO_ROOT_PASSWORD). Admin login: deploy\admin_credentials.txt
echo      Configure AI later in the admin UI, or edit deploy\.env:
echo      - MASTER_API_KEY       (your real upstream key)
echo      - AGGREGATOR_BASE_URL  (your upstream API address)
echo      - DATABASE_URL         (only if MongoDB is not on this machine)
echo.
echo   2. Start the server:
echo      - Recommended: right-click install-service.bat, Run as administrator
echo        (Windows service, auto-start, OS-level sandbox isolation)
echo      - Quick trial: run start.bat (foreground window)
echo.
echo   3. Open browser: http://127.0.0.1:8000
echo      Username / password: see deploy\admin_credentials.txt
echo.
echo   Security note: deploy\.env is restricted to current user, SYSTEM and Administrators.
echo ============================================================
if not "%AITP_QUIET%"=="1" pause
