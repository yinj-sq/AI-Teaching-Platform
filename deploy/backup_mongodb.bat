@echo off
rem ============================================================
rem  AI Teaching Platform - MongoDB + 数据文件一键备份（Windows）
rem  用法：
rem    1) 直接双击 / 命令行无参运行：
rem         backup_mongodb.bat
rem       认证信息从环境变量读取（见下），缺省按无认证 localhost 处理。
rem    2) 通过 URI 参数指定连接（含凭据，推荐）：
rem         backup_mongodb.bat "mongodb://ai_classroom:你的密码@localhost:27017/?authSource=admin"
rem    3) 环境变量方式（与 URI 二选一，优先 URI）：
rem        MONGODB_URI      mongodb://user:pass@host:27017/?authSource=admin
rem        MONGODB_USERNAME / MONGODB_PASSWORD（另配 MONGODB_AUTH_DB，默认 admin）
rem    Docker Compose MongoDB 带 root 认证（authSource=admin），务必按 2)/3) 传入凭据，
rem    否则 mongodump 必失败（"command find requires authentication"）。
rem  注意：batch 对 % 与 ! 有特殊解释，密码请避免包含这两个字符；含特殊字符的密码
rem    （如 & 空格）必须整体加引号传入。
rem  定时任务（每日 02:30）：
rem    schtasks /create /tn "AITP-Backup" /tr "C:\AITP\deploy\backup_mongodb.bat" /sc daily /st 02:30 /ru SYSTEM
rem  产物：deploy\backups\<时间戳>\mongo_<时间戳>\  +  data_<时间戳>.zip
rem  保留：最近 KEEP_DAYS 天（环境变量 KEEP_DAYS 可调，默认 30）
rem ============================================================
setlocal enabledelayedexpansion

rem ---- Docker 部署检测（P2-9）：Compose 部署的 MongoDB 在容器内，本机 mongodump 无法直连 ----
set "DOCKER_MONGO_FOUND="
for /f %%i in ('docker ps --format "{{.Names}}" 2^>nul ^| findstr /C:"apigate-mongodb"') do set "DOCKER_MONGO_FOUND=1"
if defined DOCKER_MONGO_FOUND (
    echo.
    echo [警告] 检测到 Docker Compose 的 MongoDB 容器（apigate-mongodb）正在运行。
    echo        Compose 默认不把 27017 暴露到宿主机，本机 mongodump 无法直连容器。
    echo        Docker 部署请改用 WSL/Linux 执行 deploy\backup_mongodb.sh
    echo        （脚本自动在容器内执行 mongodump，并导出 data 卷备份）。
    echo        若你已在自建 compose 文件中为 mongodb 容器映射了宿主机端口
    echo        （如 "27017:27017"），可忽略本警告，继续用下方本机 mongodump 逻辑。
    echo.
)

set "PROJ_DIR=%~dp0.."
set "BACKUP_DIR=%PROJ_DIR%\deploy\backups"
set "DB_NAME=ai_classroom"
set "KEEP_DAYS=%KEEP_DAYS%"
if "%KEEP_DAYS%"=="" set "KEEP_DAYS=30"

rem ---- 连接参数：命令行参数（URI）> 环境变量 MONGODB_URI > MONGODB_USERNAME/PASSWORD > 本机无认证 ----
set "URI_ARG="
set "AUTH_ARGS="
if not "%~1"=="" (
    set "MONGODB_URI=%~1"
) else if not "%MONGODB_URI%"=="" (
    rem 已从环境变量取到 MONGODB_URI，无需处理
) else if not "%MONGODB_USERNAME%"=="" (
    set "AUTH_ARGS=--username "%MONGODB_USERNAME%" --password "%MONGODB_PASSWORD%""
    if "%MONGODB_AUTH_DB%"=="" (set "AUTH_ARGS=!AUTH_ARGS! --authenticationDatabase=admin") else (set "AUTH_ARGS=!AUTH_ARGS! --authenticationDatabase=%MONGODB_AUTH_DB%")
) else (
    echo [警告] 无凭据参数：若 MongoDB 已开启认证，备份将失败。
)
if not "%MONGODB_URI%"=="" set "URI_ARG=--uri "%MONGODB_URI%""

rem ---- 动态定位 mongodump（按优先级：环境变量 MONGODB_BIN → PATH → 常见安装版本目录）----
set "MONGODUMP="
if not "%MONGODB_BIN%"=="" if exist "%MONGODB_BIN%\mongodump.exe" set "MONGODUMP=%MONGODB_BIN%\mongodump.exe"
if "%MONGODUMP%"=="" (
    for /f "delims=" %%i in ('where mongodump 2^>nul') do if not defined MONGODUMP set "MONGODUMP=%%i"
)
if "%MONGODUMP%"=="" (
    rem 审查 P2：通用探测——遍历 Server 目录下任意版本子目录（按名称倒序取最新）
    for /f "delims=" %%d in ('dir /b /ad /o-n "C:\Program Files\MongoDB\Server\*" 2^>nul') do (
        if not defined MONGODUMP if exist "C:\Program Files\MongoDB\Server\%%d\bin\mongodump.exe" set "MONGODUMP=C:\Program Files\MongoDB\Server\%%d\bin\mongodump.exe"
    )
)
if "%MONGODUMP%"=="" (
    echo [错误] 未找到 mongodump.exe。请安装 MongoDB Database Tools，或设置环境变量 MONGODB_BIN 指向其 bin 目录。
    exit /b 1
)
echo [信息] 使用 mongodump: %MONGODUMP%

rem ---- 时间戳（PowerShell 生成，规避区域日期格式差异；秒级避免同分钟重复备份相互覆盖）----
for /f %%i in ('powershell -NoProfile -Command "Get-Date -Format yyyyMMdd_HHmmss"') do set "STAMP=%%i"
set "OUT=%BACKUP_DIR%\%STAMP%"
mkdir "%OUT%" 2>nul

echo [1/3] 备份 MongoDB 数据库 %DB_NAME% ...
"%MONGODUMP%" %URI_ARG% %AUTH_ARGS% --db %DB_NAME% --out "%OUT%\mongo_%STAMP%"
if errorlevel 1 (
    echo [错误] mongodump 执行失败。检查：
    echo       1. MongoDB 服务是否运行；2. URI/用户名密码是否正确（Docker Compose 需 authSource=admin）；
    echo       3. MONGODB_BIN 是否指向正确版本目录。
    exit /b 1
)

echo [2/3] 备份用户上传文件（data/）...
REM 终审五批（P3）：优先使用系统自带 tar.exe（Win10 1803+ 内置，速度快且无
REM 2GB 上限）——Compress-Archive 大数据量（网盘可达数 GB）慢且旧版有 2GB 上限。
where tar >nul 2>nul
if %errorlevel%==0 (
    tar.exe -a -c -f "%OUT%\data_%STAMP%.zip" -C "%PROJ_DIR%" data
    if errorlevel 1 echo [警告] data/ 压缩失败（tar.exe）
) else (
    powershell -NoProfile -Command "Compress-Archive -Path '%PROJ_DIR%\data\*' -DestinationPath '%OUT%\data_%STAMP%.zip' -Force"
    if errorlevel 1 echo [警告] data/ 压缩失败
)

echo [3/3] 清理 %KEEP_DAYS% 天前的旧备份...
forfiles /p "%BACKUP_DIR%" /d -%KEEP_DAYS% /c "cmd /c if @isdir==TRUE rd /s /q ""@path""" 2>nul

echo.
echo 备份完成：%OUT%
echo 恢复方法见 docs/WINDOWS_DEPLOY.md「备份与恢复」章节
endlocal
