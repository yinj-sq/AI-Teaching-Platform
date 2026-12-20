; ============================================================
; AI Teaching Platform V6.4.1 Setup Script (NSIS)
; Copyright (c) 2026 YINJUN
; ============================================================

Unicode true  ; Enable UTF-8 mode for source encoding

Var NEWENV   ; 1 = deploy\.env 由本次安装新建（否则保留已有配置）

!include "MUI2.nsh"
!include "LogicLib.nsh"
!include "FileFunc.nsh"

; ==================== Product Information ====================
!define PRODUCT_NAME "AI Teaching Platform"
!define PRODUCT_VERSION "6.4.1"
!define PRODUCT_PUBLISHER "YINJUN"
!define PRODUCT_WEB_SITE ""   ; 无公开官网，留空（卸载/属性页网址空白）
!define PRODUCT_UNINST_KEY "Software\Microsoft\Windows\CurrentVersion\Uninstall\${PRODUCT_NAME}"
!define PRODUCT_UNINST_ROOT_KEY "HKLM"

; ==================== Setup Information ====================
Name "${PRODUCT_NAME} V${PRODUCT_VERSION}"
OutFile "AI-Teaching-Platform-V6.4.1-Setup.exe"
InstallDir "C:\AITP"
InstallDirRegKey HKLM "Software\${PRODUCT_NAME}" "Install_Dir"
RequestExecutionLevel admin
SetCompressor lzma

; ==================== Version Information ====================
; V5.0：VIProductVersion/VIFileVersion 必须为 4 段数字——PRODUCT_VERSION 为
; 3 段（5.0.0），拼接 ".0" 得 4 段（5.0.0.0）；切勿把 PRODUCT_VERSION 改成
; 4 段（会拼成 5 段导致 makensis 报错）。
VIProductVersion "${PRODUCT_VERSION}.0"
VIFileVersion "${PRODUCT_VERSION}.0"
VIAddVersionKey "ProductName" "${PRODUCT_NAME}"
VIAddVersionKey "ProductVersion" "${PRODUCT_VERSION}"
VIAddVersionKey "FileVersion" "${PRODUCT_VERSION}.0"
VIAddVersionKey "CompanyName" "${PRODUCT_PUBLISHER}"
VIAddVersionKey "LegalCopyright" "Copyright (c) 2026 ${PRODUCT_PUBLISHER}"
VIAddVersionKey "FileDescription" "${PRODUCT_NAME} Setup Program"
VIAddVersionKey "OriginalFilename" "AI-Teaching-Platform-V6.4.1-Setup.exe"

; ==================== Icon Settings ====================
Icon "icon.ico"
UninstallIcon "icon.ico"

; ==================== MUI Interface Settings ====================
!define MUI_ABORTWARNING
!define MUI_ICON "icon.ico"
!define MUI_UNICON "icon.ico"
!define MUI_WELCOMEFINISHPAGE_BITMAP "welcome.bmp"
!define MUI_HEADERIMAGE
!define MUI_HEADERIMAGE_BITMAP "header.bmp"
!define MUI_HEADERIMAGE_UNBITMAP "header.bmp"

; ==================== Page Sequence ====================
!insertmacro MUI_PAGE_WELCOME
!insertmacro MUI_PAGE_LICENSE "LICENSE"
!insertmacro MUI_PAGE_DIRECTORY
!insertmacro MUI_PAGE_COMPONENTS
!insertmacro MUI_PAGE_INSTFILES
!insertmacro MUI_PAGE_FINISH

; ==================== Uninstall Pages ====================
!insertmacro MUI_UNPAGE_WELCOME
!insertmacro MUI_UNPAGE_CONFIRM
!insertmacro MUI_UNPAGE_INSTFILES
!insertmacro MUI_UNPAGE_FINISH

; ==================== Language ====================
!insertmacro MUI_LANGUAGE "SimpChinese"
!insertmacro MUI_RESERVEFILE_LANGDLL

; ==================== Install Sections ====================
Section "!Main Program" SecMain
  SectionIn RO

  ; 覆盖安装：先停止正在运行的旧服务，释放被占用的 nssm.exe（以及 venv 内
  ; Python/DLL）文件句柄，避免 NSIS 覆盖 C:\AITP\nssm.exe 时弹出
  ; “无法打开文件进行写入”的 Abort/Retry/Ignore 对话框。
  DetailPrint "Stopping existing backend service (if any)..."
  nsExec::ExecToStack '"$SYSDIR\sc.exe" query AI-Teaching-Backend'
  Pop $0
  Pop $1
  ${If} $0 == 0
    nsExec::ExecToLog '"$SYSDIR\WindowsPowerShell\v1.0\powershell.exe" -NoLogo -NoProfile -NonInteractive -Command "Stop-Service -Name AI-Teaching-Backend -Force -ErrorAction SilentlyContinue; (Get-Service -Name AI-Teaching-Backend -ErrorAction SilentlyContinue).WaitForStatus([System.ServiceProcess.ServiceControllerStatus]::Stopped,[TimeSpan]::FromSeconds(30))"'
    Pop $0
    ${If} $0 != 0
      DetailPrint "WARNING: graceful stop timed out; forcing service process termination..."
      nsExec::ExecToLog '"$SYSDIR\taskkill.exe" /F /FI "SERVICES eq AI-Teaching-Backend"'
      nsExec::ExecToLog '"$SYSDIR\sc.exe" stop AI-Teaching-Backend'
    ${EndIf}
    ; 等待 NSSM 进程完全退出，确保 nssm.exe 文件句柄已释放
    Sleep 1500
    DetailPrint "Existing service stopped; continuing installation."
  ${Else}
    DetailPrint "No existing backend service found; fresh install."
  ${EndIf}

  SetOutPath "$INSTDIR"
  
  ; 排除列表：.agents（agent 配置目录）与 .gitignore（git 忽略规则）为开发
  ; 工具文件，运行时无用，不打包（修复：原实现漏排除，安装/卸载后残留）
  ; 终审修复（P2）：移除其他项目残留的 MusicGeneration.txt 排除项；补 /x logs
  ; （开发机日志目录此前仅排 *.log，空目录及子目录可能被打进安装包）
  ; V4.4.7：排除构建机残留的 .env——真实密钥（MASTER_API_KEY/SECRET_KEY 等）
  ; 不得随安装包分发（安装时由 backend\.env.example 生成 deploy\.env）。
  ; 终审修复（P2-1）：掩码必须写 .env 而非 backend\.env——NSIS 的 /x 掩码按
  ; 文件名匹配（不含路径部分），带路径的 backend\.env 永远匹配不到任何文件；
  ; 改用 .env 后命中所有目录下的 .env（如 backend\.env），.env.example 因
  ; 文件名不同不受影响。
  ; 终审十七批（P2/P3）：补排除 _ui_fixture.json（UI 探针本地产物，内含测试
  ; 班级 id 与学生邀请码登录凭据，项目约定绝不入库/分发）与
  ; settings.json / err.txt / out.txt / _check.js（构建机调试残留，settings.json
  ; 可能含 API Token——.dockerignore 已排除但 NSIS 掩码此前遗漏）。
  ; 终审十八批（P1）：补排除 _ui_shots（UI 探针截图输出目录，约 19 张 PNG
  ; 1.2MB——NSIS 掩码命中目录名即整树剪枝）。
  ; V6.0：排除旧版完整屏蔽词字典（docs\屏蔽词字典.txt）——安装包默认无屏蔽词，
  ; 只保留「屏蔽词字典(无过滤规则).txt」与两份可下载模板；旧字典仍留在源码仓
  ; 供测试作夹具，但不随安装包分发，避免误以为默认启用过滤。
  ; V6.1：排除根目录 1\（学校原始题库素材：doc 试卷 + 程序模板）——
  ; 运行时只需要 backend\assets\python_bank 的派生题库，原始素材不入安装包。
  File /r /x venv /x deploy /x pack /x __pycache__ /x .git /x .claude /x .agents /x .gitignore /x node_modules /x "*.log" /x "*.pyc" /x "data" /x logs /x "docker-compose.yml" /x "docker-compose.https.yml" /x "Dockerfile" /x "Dockerfile.sandbox" /x "requirements-sandbox.txt" /x "setup.sh" /x ".dockerignore" /x ".pytest_cache" /x "nginx.conf" /x "nginx.https.conf" /x ".env" /x "tests" /x "requirements-linux.txt" /x ".gitattributes" /x "_ui_fixture.json" /x "_ui_result.json" /x "_ui_shots" /x "settings.json" /x "err.txt" /x "out.txt" /x "_check.js" /x "*.gz" /x "node_modules" /x "app.js.broken" /x "o.txt" /x "_chunk*.js" /x "_test.js" /x "test*.js" /x "屏蔽词字典.txt" /x "1" /x "_isolated_review_run.log" /x "dist" /x "staging-*" "..\*.*"
  
  File "LICENSE"
  File "nssm.exe"
  File "install.bat"
  File "install-service.bat"
  File "uninstall-service.bat"
  File "icon.ico"
  
  CreateDirectory "$INSTDIR\deploy"
  ; 修复：deploy 目录整体被上方 /x deploy 排除（避免打入开发机配置/日志），
  ; 但 backup_mongodb.bat 是文档指引用户做每日数据库备份的工具，原安装包缺失，
  ; 导致打包安装用户没有任何备份手段；此处单独打入该脚本到 deploy\ 下。
  SetOutPath "$INSTDIR\deploy"
  File "..\deploy\backup_mongodb.bat"
  SetOutPath "$INSTDIR"
  CreateDirectory "$INSTDIR\deploy\certs"
  IfFileExists "$INSTDIR\deploy\certs\README.md" cert_readme_exists cert_readme_create
cert_readme_create:
    FileOpen $2 "$INSTDIR\deploy\certs\README.md" w
    FileWrite $2 "Put HTTPS certificates here when using `docker-compose.https.yml`:$\r$\n"
    FileWrite $2 "$\r$\n"
    FileWrite $2 "- `fullchain.pem`$\r$\n"
    FileWrite $2 "- `privkey.pem`$\r$\n"
    FileWrite $2 "$\r$\n"
    FileWrite $2 "For LAN HTTPS with an IP address, the certificate must include that IP in SAN.$\r$\n"
    FileClose $2
    DetailPrint "Created deploy\certs\README.md."
    Goto cert_readme_done
cert_readme_exists:
    DetailPrint "deploy\certs\README.md already exists; keeping existing certificate notes."
cert_readme_done:

  IfFileExists "$INSTDIR\deploy\.env" env_exists env_create
env_create:
    StrCpy $NEWENV "1"
    CopyFiles "$INSTDIR\backend\.env.example" "$INSTDIR\deploy\.env"
    DetailPrint "NOTE: run install.bat to auto-generate secrets (SECRET_KEY /"
    DetailPrint "      ADMIN_PASSWORD / ...). Upstream API keys may be configured"
    DetailPrint "      after login in the admin System Configuration page."
    DetailPrint "Created deploy\.env from backend\.env.example."
    Goto env_done
env_exists:
    DetailPrint "deploy\.env already exists; keeping existing configuration."
env_done:

  ; Restrict .env to current user only (NTFS icacls)
  ; 注意：icacls / nsExec 均不会展开 %USERNAME% 或 $USERNAME，
  ; 必须先用 ReadEnvStr 取到真实用户名再拼接，否则会授权给不存在的账号 "$USERNAME" 而失败。
  ReadEnvStr $3 "USERNAME"
  ; 修复：NSSM 服务以 LocalSystem 运行，必须给 SYSTEM 保留读写权限——
  ; 读权限缺失则服务启动时读取 deploy\.env 被拒（PermissionError）导致后端起不来；
  ; 终审修复：写权限缺失则管理员在前端"系统配置"保存时 update_env() 抛
  ; PermissionError 返回 500（写 .env.tmp + os.replace 均需目录/文件写权限）
  ; V5.3 审查修复（P2）：补 Administrators（SID）——与文档/update_env 口径一致，
  ; 否则另一名管理员执行升级/密钥初始化时可能读不到 .env
  nsExec::ExecToLog 'icacls "$INSTDIR\deploy\.env" /inheritance:r /grant:r "$3:(R,W)" "SYSTEM:(R,W)" "*S-1-5-32-544:(R,W)" /remove "Everyone" /remove "Users"'
  Pop $0
  ${If} $0 == 0
    DetailPrint "deploy\.env permissions locked down to current user only."
  ${Else}
    DetailPrint "WARNING: failed to tighten .env permissions. Please run manually: icacls $INSTDIR\deploy\.env /inheritance:r /grant:r $\"$3:(R,W)$\" /remove Everyone"
  ${EndIf}

  CreateDirectory "$SMPROGRAMS\${PRODUCT_NAME}"
  CreateShortCut "$SMPROGRAMS\${PRODUCT_NAME}\Start Service.lnk" "$INSTDIR\start.bat" "" "$INSTDIR\icon.ico"
  CreateShortCut "$SMPROGRAMS\${PRODUCT_NAME}\Edit Config (deploy\.env).lnk" "notepad.exe" "\"$INSTDIR\deploy\.env\""
  CreateShortCut "$SMPROGRAMS\${PRODUCT_NAME}\Uninstall.lnk" "$INSTDIR\Uninstall.exe"
  
  WriteRegStr HKLM "Software\${PRODUCT_NAME}" "Install_Dir" "$INSTDIR"
  WriteRegStr ${PRODUCT_UNINST_ROOT_KEY} "${PRODUCT_UNINST_KEY}" "DisplayName" "${PRODUCT_NAME}"
  WriteRegStr ${PRODUCT_UNINST_ROOT_KEY} "${PRODUCT_UNINST_KEY}" "UninstallString" "$INSTDIR\Uninstall.exe"
  WriteRegStr ${PRODUCT_UNINST_ROOT_KEY} "${PRODUCT_UNINST_KEY}" "DisplayIcon" "$INSTDIR\icon.ico"
  WriteRegStr ${PRODUCT_UNINST_ROOT_KEY} "${PRODUCT_UNINST_KEY}" "DisplayVersion" "${PRODUCT_VERSION}"
  WriteRegStr ${PRODUCT_UNINST_ROOT_KEY} "${PRODUCT_UNINST_KEY}" "Publisher" "${PRODUCT_PUBLISHER}"
  ; 终审修复：控制面板隐藏无实际功能的"修改/修复"按钮（MUI 安装器不支持）
  WriteRegDWORD ${PRODUCT_UNINST_ROOT_KEY} "${PRODUCT_UNINST_KEY}" "NoModify" 1
  WriteRegDWORD ${PRODUCT_UNINST_ROOT_KEY} "${PRODUCT_UNINST_KEY}" "NoRepair" 1
  
  WriteUninstaller "$INSTDIR\Uninstall.exe"
  
SectionEnd

Section "Create Virtual Environment and Install Dependencies" SecVenv
  SectionIn RO
  
  SetOutPath "$INSTDIR"
  
  DetailPrint "Checking Python 3.11+..."
  ; 终审修复：原仅 python --version 存在性校验，Python 3.9/2.x 也会通过，
  ; 随后在 pip/venv 阶段才以晦涩错误暴露。改为用 Python 自身判定版本。
  nsExec::ExecToLog 'python -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)"'
  Pop $0

  ${If} $0 != 0
    ${IfNot} ${Silent}
      MessageBox MB_OK|MB_ICONSTOP "Python 3.11+ not found! Please install Python 3.11 or newer first."
    ${EndIf}
    Abort
  ${EndIf}
  
  DetailPrint "Creating virtual environment..."
  nsExec::ExecToLog 'python -m venv "$INSTDIR\venv"'
  Pop $0
  
  ${If} $0 != 0
    ${IfNot} ${Silent}
      MessageBox MB_OK|MB_ICONSTOP "Failed to create virtual environment!"
    ${EndIf}
    Abort
  ${EndIf}
  
  DetailPrint "Installing Python dependencies..."
  DetailPrint "Upgrading pip..."
  nsExec::ExecToLog '"$INSTDIR\venv\Scripts\python.exe" -m pip install --upgrade pip'
  Pop $0

  ; 终审修复：PIP_INDEX_URL 环境变量优先——与 install.bat/start.bat 的
  ; 自定义 pip 源支持对齐；未设置时走下方镜像回退链
  ReadEnvStr $R0 "PIP_INDEX_URL"
  ${If} $R0 != ""
    StrCpy $1 "PIP_INDEX_URL"
    nsExec::ExecToLog '"$INSTDIR\venv\Scripts\python.exe" -m pip install --timeout 300 --retries 3 -r "$INSTDIR\backend\requirements.txt" -i "$R0"'
    Pop $0
    Goto pip_done
  ${EndIf}
  DetailPrint "Installing requirements (Tsinghua mirror)..."
  StrCpy $1 "Tsinghua"
  nsExec::ExecToLog '"$INSTDIR\venv\Scripts\python.exe" -m pip install --timeout 300 --retries 3 -r "$INSTDIR\backend\requirements.txt" -i https://pypi.tuna.tsinghua.edu.cn/simple'
  Pop $0

  ${If} $0 != 0
    DetailPrint "Tsinghua mirror failed, trying Alibaba mirror..."
    StrCpy $1 "Alibaba"
    nsExec::ExecToLog '"$INSTDIR\venv\Scripts\python.exe" -m pip install --timeout 300 --retries 3 -r "$INSTDIR\backend\requirements.txt" -i https://mirrors.aliyun.com/pypi/simple/'
    Pop $0
  ${EndIf}

  ${If} $0 != 0
    DetailPrint "Alibaba mirror failed, trying USTC mirror..."
    StrCpy $1 "USTC"
    nsExec::ExecToLog '"$INSTDIR\venv\Scripts\python.exe" -m pip install --timeout 300 --retries 3 -r "$INSTDIR\backend\requirements.txt" -i https://pypi.mirrors.ustc.edu.cn/simple/'
    Pop $0
  ${EndIf}

  ${If} $0 != 0
    DetailPrint "All mirrors failed, trying official PyPI..."
    StrCpy $1 "PyPI"
    nsExec::ExecToLog '"$INSTDIR\venv\Scripts\python.exe" -m pip install --timeout 300 --retries 3 -r "$INSTDIR\backend\requirements.txt"'
    Pop $0
  ${EndIf}

pip_done:
  ${If} $0 != 0
    DetailPrint "============================================"
    DetailPrint "WARNING: Python dependencies install FAILED!"
    DetailPrint ""
    DetailPrint "All 4 sources (Tsinghua, Alibaba, USTC, PyPI) failed."
    DetailPrint "Possible causes:"
    DetailPrint "  1. No internet connection"
    DetailPrint "  2. Firewall/antivirus blocking pip"
    DetailPrint "  3. Python version too old (need 3.11+)"
    DetailPrint ""
    DetailPrint "To manually install, run this command:"
    DetailPrint '  $INSTDIR\venv\Scripts\python.exe -m pip install -r $INSTDIR\backend\requirements.txt'
    DetailPrint "============================================"
    ${IfNot} ${Silent}
      MessageBox MB_OK|MB_ICONEXCLAMATION "Some dependencies failed to install.$\n$\nAll mirror sources were tried but failed.$\nPlease check the log window above for the manual fix command."
    ${EndIf}
  ${Else}
    DetailPrint "Dependencies installed successfully from $1 mirror!"
  ${EndIf}
  ; 终审十五批：依赖就绪后自动初始化 deploy\.env 密钥（幂等）——
  ; 此前密钥初始化依赖用户手动运行 install.bat，安装包装完直接启动服务
  ; 必然被启动安全检查拒绝（SECRET_KEY / ADMIN_PASSWORD 等仍为模板占位符）。
  ; ensure_env_secrets.py 只依赖标准库，pip 部分失败时仍可运行；
  ; MASTER_API_KEY 无法自动生成，占位符时下方输出醒目警告。
  DetailPrint "Initializing deploy\.env secrets (SECRET_KEY / ADMIN_PASSWORD / ...)..."
  nsExec::ExecToLog '"$INSTDIR\venv\Scripts\python.exe" "$INSTDIR\backend\ensure_env_secrets.py" --sync-admin --allow-unconfigured-upstream'
  Pop $0
  ${If} $0 == 1
    DetailPrint "WARNING: Secret initialization failed; check the log."
    DetailPrint "         Administrative credentials must be initialized before startup."
    DetailPrint "         Upstream API keys can be set later in System Configuration."
  ${EndIf}

  
SectionEnd

Section "Register as Windows Service (Auto-start)" SecService
  
  DetailPrint "Registering Windows service..."
  CreateDirectory "$INSTDIR\logs"
  ; 安装阶段由管理员初始化账户和 ACL，避免服务中首次运行才创建账户。
  nsExec::ExecToLog '"$INSTDIR\venv\Scripts\python.exe" "$INSTDIR\backend\provision_windows_sandbox.py"'
  Pop $0
  ${If} $0 != 0
    DetailPrint "ERROR: Sandbox provisioning failed. Service registration aborted."
    SetErrorLevel 3
    Abort
  ${EndIf}

  ; 根据 deploy\.env 中的 COLLAB_MODE / WEB_CONCURRENCY 动态决定 worker 数。
  ; single（含空值/缺失）-> 1；其余 -> WEB_CONCURRENCY（1~16）否则 4。
  FileOpen $2 "$INSTDIR\register-service.bat" w
  FileWrite $2 "@echo off$\r$\n"
  FileWrite $2 "setlocal enabledelayedexpansion$\r$\n"
  FileWrite $2 "set $\"WORKERS=1$\"$\r$\n"
  FileWrite $2 "set $\"COLLAB_MODE=$\"$\r$\n"
  FileWrite $2 "set $\"WEB_CONCURRENCY=$\"$\r$\n"
  FileWrite $2 "if exist $\"%~dp0deploy\.env$\" ($\r$\n"
  FileWrite $2 "  for /f $\"usebackq tokens=1,* delims==$\" %%A in ($\"%~dp0deploy\.env$\") do ($\r$\n"
  FileWrite $2 "    set $\"K=%%A$\"$\r$\n"
  FileWrite $2 "    set $\"V=%%B$\"$\r$\n"
  FileWrite $2 "    for /f $\"tokens=1 delims=# $\" %%C in ($\"!V!$\") do set $\"V=%%C$\"$\r$\n"
  FileWrite $2 "    if /i $\"!K!$\"==$\"COLLAB_MODE$\" set $\"COLLAB_MODE=!V!$\"$\r$\n"
  FileWrite $2 "    if /i $\"!K!$\"==$\"WEB_CONCURRENCY$\" set $\"WEB_CONCURRENCY=!V!$\"$\r$\n"
  FileWrite $2 "  )$\r$\n"
  FileWrite $2 ")$\r$\n"
  ; 终审七批（P1）：worker 判定与 start.bat / install-service.bat / 后端
  ; utils.deployment_worker_count 完全对齐。原实现三处分叉：
  ;   ① 空 COLLAB_MODE 落入 "not single" 分支得 4 worker，而后端把空值归一化为
  ;      single=1——NSSM 起 4 个进程却按 1 均摊全局并发/QPS/TPM，额度超发 4 倍，
  ;      且协作内存态被多进程打散；
  ;   ② single 下 WEB_CONCURRENCY 仍无条件覆盖为多 worker（同上后果）；
  ;   ③ 无 16 上限截断（填 99 就起 99 个进程，后端却按 16 均摊）。
  FileWrite $2 "if $\"!COLLAB_MODE!$\"==$\"$\" set $\"COLLAB_MODE=single$\"$\r$\n"
  FileWrite $2 "if /i $\"!COLLAB_MODE!$\"==$\"single$\" ($\r$\n"
  FileWrite $2 "  set $\"WORKERS=1$\"$\r$\n"
  FileWrite $2 ") else ($\r$\n"
  FileWrite $2 "  set $\"WORKERS=4$\"$\r$\n"
  FileWrite $2 "  echo !WEB_CONCURRENCY!| findstr /r $\"^[1-9][0-9]*$$$\" >nul$\r$\n"
  FileWrite $2 "  if not errorlevel 1 set $\"WORKERS=!WEB_CONCURRENCY!$\"$\r$\n"
  FileWrite $2 "  if !WORKERS! GTR 16 set $\"WORKERS=16$\"$\r$\n"
  FileWrite $2 ")$\r$\n"
  FileWrite $2 "echo [INFO] COLLAB_MODE=!COLLAB_MODE! WEB_CONCURRENCY=!WEB_CONCURRENCY! -^> workers=!WORKERS!$\r$\n"
  ; 注册前初始化身份密钥；上游API Key允许在后台后配。
  FileWrite $2 "REM 终审十五批：注册前密钥预检$\r$\n"
  FileWrite $2 "$\"%~dp0venv\Scripts\python.exe$\" $\"%~dp0backend\ensure_env_secrets.py$\" --sync-admin --allow-unconfigured-upstream$\r$\n"
  FileWrite $2 "if errorlevel 2 (echo [%date% %time%] preflight rc=2 -^> %~dp0logs\install-service.log& exit /b 1)$\r$\n"
  FileWrite $2 "if errorlevel 1 ($\r$\n"
  FileWrite $2 "  echo [%date% %time%] identity secret initialization failed -^> %~dp0logs\install-service.log$\r$\n"
  FileWrite $2 "  echo [ERROR] Secret initialization failed.$\r$\n"
  FileWrite $2 "  echo         Check deploy\.env permissions and the initialization log,$\r$\n"
  FileWrite $2 "  echo         then rerun install-service.bat.$\r$\n"
  FileWrite $2 "  exit /b 1$\r$\n"
  FileWrite $2 ")$\r$\n"
  ; 终审修复：重装/升级时服务已存在（nssm install 报错且不刷新参数）——
  ; 先查询存在性（sc query 错误码 1060=不存在）再停删旧实例
  FileWrite $2 "sc query AI-Teaching-Backend >nul 2>&1$\r$\n"
  FileWrite $2 "if not errorlevel 1060 ($\r$\n"
  FileWrite $2 "  echo [INFO] Service already exists, removing old instance first...$\r$\n"
  FileWrite $2 "  $\"%~dp0nssm.exe$\" stop AI-Teaching-Backend >nul 2>&1$\r$\n"
  FileWrite $2 "  $\"%~dp0nssm.exe$\" remove AI-Teaching-Backend confirm >nul 2>&1$\r$\n"
  FileWrite $2 ")$\r$\n"
  FileWrite $2 "$\"%~dp0nssm.exe$\" install AI-Teaching-Backend $\"%~dp0venv\Scripts\python.exe$\" $\"-m uvicorn main:app --host 0.0.0.0 --port 8000 --workers !WORKERS!$\"$\r$\n"
  FileWrite $2 "exit /b !errorlevel!$\r$\n"
  FileClose $2
  ; 终审修复：CreateProcess 不能直接执行 .bat（error 193）——经 cmd /c 包裹；
  ; 并检查退出码，注册失败时明确告警（原实现错误码从未检查，注册静默失效时
  ; 后续 nssm set/start 全部失败，安装完成却仍宣称"registered"）
  ; 非零退出说明初始化/注册失败，不继续假报服务安装成功。
  nsExec::ExecToLog 'cmd /c ""$INSTDIR\register-service.bat""'
  Pop $0
  ${If} $0 != 0
    DetailPrint "Service registration script failed (exit code $0)."
    ${IfNot} ${Silent}
      MessageBox MB_OK|MB_ICONSTOP "Service registration script failed (exit code $0).$\n$\nPlease check the log above, then run install-service.bat manually."
    ${EndIf}
    SetErrorLevel 1
    Abort
  ${EndIf}
  Delete "$INSTDIR\register-service.bat"
  nsExec::ExecToLog '"$INSTDIR\nssm.exe" set AI-Teaching-Backend AppDirectory "$INSTDIR\backend"'
  nsExec::ExecToLog '"$INSTDIR\nssm.exe" set AI-Teaching-Backend DisplayName "${PRODUCT_NAME} Backend"'
  nsExec::ExecToLog '"$INSTDIR\nssm.exe" set AI-Teaching-Backend Description "${PRODUCT_NAME} V${PRODUCT_VERSION} - Multi-model AI Teaching Platform. Copyright (c) 2026 ${PRODUCT_PUBLISHER}"'
  nsExec::ExecToLog '"$INSTDIR\nssm.exe" set AI-Teaching-Backend Start SERVICE_AUTO_START'
  nsExec::ExecToLog '"$INSTDIR\nssm.exe" set AI-Teaching-Backend AppStdout "$INSTDIR\logs\stdout.log"'
  nsExec::ExecToLog '"$INSTDIR\nssm.exe" set AI-Teaching-Backend AppStderr "$INSTDIR\logs\stderr.log"'
  ; 审查 P2：原设置 AppEnvironmentExtra ENV_FILE——config.py 的 ENV_FILE 由
  ; __file__ 硬编码派生，不读环境变量，死配置已移除。NSSM 日志轮转（5MB）
  nsExec::ExecToLog '"$INSTDIR\nssm.exe" set AI-Teaching-Backend AppRotateFiles 1'
  nsExec::ExecToLog '"$INSTDIR\nssm.exe" set AI-Teaching-Backend AppRotateBytes 5242880'
  nsExec::ExecToLog '"$INSTDIR\nssm.exe" set AI-Teaching-Backend AppRotateOnline 1'
  ; 终审修复：显式崩溃自动重启（AppExit Default Restart + 5 秒延迟）——
  ; WINDOWS_DEPLOY.md 承诺"崩溃自动重启"，原配置依赖 NSSM 默认行为
  nsExec::ExecToLog '"$INSTDIR\nssm.exe" set AI-Teaching-Backend AppExit Default Restart'
  nsExec::ExecToLog '"$INSTDIR\nssm.exe" set AI-Teaching-Backend AppRestartDelay 5000'

  ; 终审修复：防火墙放行 8000 端口——服务以 LocalSystem 监听 0.0.0.0:8000
  ; 不触发交互弹窗，内网教室访问（服务器内网 IP:8000）默认被入站拦截
  DetailPrint "Adding Windows Firewall inbound rule for port 8000..."
  nsExec::ExecToLog 'netsh advfirewall firewall add rule name="AI Teaching Platform Backend" dir=in action=allow protocol=TCP localport=8000'
  Pop $0
  ${If} $0 != 0
    DetailPrint "WARNING: failed to add firewall rule (netsh advfirewall unavailable or not elevated)."
  ${EndIf}

  DetailPrint "Checking port 8000 availability..."
  nsExec::ExecToLog '"$SYSDIR\WindowsPowerShell\v1.0\powershell.exe" -NoLogo -NoProfile -NonInteractive -Command "if( Get-NetTCPConnection -LocalPort 8000 -State Listen -ErrorAction SilentlyContinue ){exit 0}else{exit 1}"'
  Pop $0
  ${If} $0 == 0
    ${IfNot} ${Silent}
      MessageBox MB_OK|MB_ICONEXCLAMATION "Port 8000 is already in use!$\n$\nThe service may fail to start if another program is bound to it.$\nCheck: netstat -ano | findstr :8000"
    ${EndIf}
  ${EndIf}

  DetailPrint "Starting service..."
  nsExec::ExecToLog '"$INSTDIR\nssm.exe" start AI-Teaching-Backend'
  Pop $0
  ; 终审修复：启动后等待 5 秒并校验 RUNNING 状态（与 install-service.bat 同型）——
  ; deploy\.env 为模板占位符/MongoDB 未装时服务必停，原安装完成页仍宣称
  ; "running"，用户点击即 404 且无任何指引
  ; V5.0.5: polling check (max 30s, every 2s) - single Sleep 5000 check misleads
  ; on first-start START_PENDING and on crash-loop still-running first 5s.
  StrCpy $3 "2"
  StrCpy $4 "0"
PollLoop:
  nsExec::ExecToLog '"$SYSDIR\WindowsPowerShell\v1.0\powershell.exe" -NoLogo -NoProfile -NonInteractive -Command "if( (Get-Service AI-Teaching-Backend -ErrorAction SilentlyContinue).Status -eq [System.ServiceProcess.ServiceControllerStatus]::Running ){exit 0}else{exit 1}"'
  Pop $0
  ${If} $0 == 0
    StrCpy $3 "0"
    Goto PollDone
  ${EndIf}
  IntOp $4 $4 + 1
  ${If} $4 >= 15
    Goto PollDone
  ${EndIf}
  Sleep 2000
  Goto PollLoop
PollDone:
      ${If} $3 == "0"
    ${IfNot} ${Silent}
      MessageBox MB_OK "Service registered and started!$\nService Name: AI-Teaching-Backend$\nManage via services.msc"
    ${EndIf}
  ${Else}
    ${IfNot} ${Silent}
      MessageBox MB_OK|MB_ICONEXCLAMATION "Service registered but is NOT running.$\n$\nCommon causes:$\n  - deploy\.env still contains template values (edit it, then restart: nssm restart AI-Teaching-Backend)$\n  - MongoDB is not installed / not running$\n  - port 8000 conflict$\n$\nSee logs\stdout.log and logs\stderr.log for details.$\n  - Full registration result in C:\AITP\logs\install-service.log; rerun install-service.bat (as admin)."
    ${EndIf}
  ${EndIf}
  
SectionEnd

Section /o "Create Desktop Shortcut" SecDesktop
  
  CreateShortCut "$DESKTOP\AI Teaching Platform.lnk" "$INSTDIR\start.bat" "" "$INSTDIR\icon.ico"
  
SectionEnd

; ==================== Section Descriptions ====================
LangString DESC_SecMain ${LANG_SIMPCHINESE} "Install AI Teaching Platform main files"
LangString DESC_SecVenv ${LANG_SIMPCHINESE} "Create Python virtual environment and install dependencies"
LangString DESC_SecService ${LANG_SIMPCHINESE} "Register as Windows service for auto-start"
LangString DESC_SecDesktop ${LANG_SIMPCHINESE} "Create a desktop shortcut for quick access"

!insertmacro MUI_FUNCTION_DESCRIPTION_BEGIN
  !insertmacro MUI_DESCRIPTION_TEXT ${SecMain} $(DESC_SecMain)
  !insertmacro MUI_DESCRIPTION_TEXT ${SecVenv} $(DESC_SecVenv)
  !insertmacro MUI_DESCRIPTION_TEXT ${SecService} $(DESC_SecService)
  !insertmacro MUI_DESCRIPTION_TEXT ${SecDesktop} $(DESC_SecDesktop)
!insertmacro MUI_FUNCTION_DESCRIPTION_END

; ==================== Install Success Callback ====================
Function .onInstSuccess
  ; 静默安装无弹窗，结果写入日志供批量部署核查
  ${If} ${Silent}
    FileOpen $9 "$INSTDIR\logs\install-result.log" w
    FileWrite $9 "silent install finished: ${PRODUCT_NAME} ${PRODUCT_VERSION}$\r$\n"
    FileWrite $9 "config: $INSTDIR\deploy\.env (new=$NEWENV)$\r$\n"
    FileWrite $9 "set MASTER_API_KEY and AGGREGATOR_BASE_URL in admin System Configuration to enable AI$\r$\n"
    FileClose $9
  ${EndIf}
  ${IfNot} ${Silent}
    MessageBox MB_OK|MB_ICONINFORMATION "Installation complete!$\n$\nBackend service: http://127.0.0.1:8000 (service state: see the log above).$\n$\nGenerated automatically in deploy\.env:$\n  - SECRET_KEY / SANDBOX_AUTH / ADMIN_PASSWORD / MONGO_ROOT_PASSWORD$\n  - Admin username and password: deploy\admin_credentials.txt$\n$\nSet these later in the admin System Configuration page to enable AI:$\n  - MASTER_API_KEY       (your real upstream API key)$\n  - AGGREGATOR_BASE_URL  (your upstream API address)$\n  - DATABASE_URL         (only if MongoDB is not on this machine)$\n$\nThe installer registers and starts the backend service automatically.$\nIf the service is not running, right-click C:\AITP\install-service.bat$\n-> Run as administrator to register it again.$\n$\nWorker count follows COLLAB_MODE / WEB_CONCURRENCY in deploy\.env.$\ndeploy\.env is restricted to SYSTEM + Administrators + current user.$\n$\nClick OK to finish (deploy\.env opens only if it was newly created)."
  ${EndIf}
  ${If} $NEWENV == "1"
    ${IfNot} ${Silent}
      Exec '"notepad.exe" "$INSTDIR\deploy\.env"'
    ${EndIf}
${EndIf}
FunctionEnd

; ==================== Uninstall Section ====================
Section "Uninstall"

  nsExec::ExecToLog '"$INSTDIR\nssm.exe" stop AI-Teaching-Backend'
  nsExec::ExecToLog '"$INSTDIR\nssm.exe" remove AI-Teaching-Backend confirm'
  ; 终审修复：卸载同步删除安装时添加的防火墙入站规则
  nsExec::ExecToLog 'netsh advfirewall firewall delete rule name="AI Teaching Platform Backend" >nul 2>&1'

  Delete "$DESKTOP\AI Teaching Platform.lnk"
  Delete "$SMPROGRAMS\${PRODUCT_NAME}\*.*"
  RMDir "$SMPROGRAMS\${PRODUCT_NAME}"

  DeleteRegKey HKLM "Software\${PRODUCT_NAME}"
  DeleteRegKey ${PRODUCT_UNINST_ROOT_KEY} "${PRODUCT_UNINST_KEY}"

  ; ── 开发工具残留兜底清理：.agents / .gitignore 不应出现在安装目录 ──
  ;（修复：旧安装包漏排除，安装后残留；此处确保卸载时一并删除）
  Delete "$INSTDIR\.gitignore"
  RMDir /r "$INSTDIR\.agents"

  ; ── deploy 配置目录：删除密钥与证书，保留数据库备份 ──
  ; deploy\.env 内含 API 密钥（MASTER_API_KEY / SECRET_KEY / MongoDB 密码），
  ; 卸载即不再使用，密钥不应残留在磁盘上；重装时会自动从 .env.example 重建。
  ; V5.3 审查修复（P1）：deploy\backups 可能是用户唯一的数据库/网盘备份——
  ; 不再整目录递归删除，只删密钥/证书，备份目录原样保留。
  Delete "$INSTDIR\deploy\.env"
  Delete "$INSTDIR\deploy\.env.tmp"
  Delete "$INSTDIR\deploy\admin_credentials.txt"
  Delete "$INSTDIR\deploy\sandbox_acct.txt"
  RMDir /r "$INSTDIR\deploy\certs"
  RMDir "$INSTDIR\deploy"

  ; ── 沙箱低权限账户清理（终审修复 P2-7） ──
  ; Windows 本地沙箱按需创建 AITP-Sandbox-<随机> 低权限账户（命名规则见
  ; backend/utils_sandbox.py），凭据存于 deploy\sandbox_acct.txt——上方已删除
  ; deploy 目录，残留的孤儿账户需一并清理（后端服务已在卸载开头停止，无沙箱
  ; 子进程占用；正在使用中的账户删除失败会被 -ErrorAction SilentlyContinue 忽略）。
  nsExec::ExecToLog "powershell -NoProfile -Command $\"Get-LocalUser -Name 'AITP-Sandbox-*' | Remove-LocalUser -ErrorAction SilentlyContinue$\""

  ; ── data 学生数据目录：保留（不删除用户数据） ──
  ; data\workspaces（学生网盘）与 data\assignment_attachments（作业附件）是
  ; 用户业务数据，卸载程序不擅自删除；卸载完成页会明确提醒用户自行处理。
  RMDir /r "$INSTDIR\backend"
  RMDir /r "$INSTDIR\frontend"
  RMDir /r "$INSTDIR\docs"
  RMDir /r "$INSTDIR\venv"
  RMDir /r "$INSTDIR\logs"
  Delete "$INSTDIR\start.bat"
  Delete "$INSTDIR\README.md"
  Delete "$INSTDIR\LICENSE"
  Delete "$INSTDIR\Uninstall.exe"
  Delete "$INSTDIR\icon.ico"
  Delete "$INSTDIR\nssm.exe"
  Delete "$INSTDIR\install.bat"
  Delete "$INSTDIR\install-service.bat"
  Delete "$INSTDIR\uninstall-service.bat"
  ; V5.3 审查修复（P3）：安装失败/旧版本可能遗留的调试与凭据文件
  Delete "$INSTDIR\register-service.bat"
  Delete "$INSTDIR\settings.json"
  Delete "$INSTDIR\err.txt"
  Delete "$INSTDIR\out.txt"
  Delete "$INSTDIR\_check.js"
  Delete "$INSTDIR\backend\_ui_fixture.json"
  Delete "$INSTDIR\backend\_ui_result.json"
  RMDir /r "$INSTDIR\backend\_ui_shots"

  DetailPrint "已删除：程序文件与 deploy 中的密钥/证书"
  DetailPrint "保留：$INSTDIR\data（学生网盘/作业附件）与 $INSTDIR\deploy\backups（数据库备份），请自行决定是否删除"
  RMDir "$INSTDIR"

SectionEnd

Function un.onInit
  ${IfNot} ${Silent}
    MessageBox MB_ICONQUESTION|MB_YESNO|MB_DEFBUTTON2 "Are you sure to uninstall ${PRODUCT_NAME}?" IDYES +2
  ${EndIf}
  Abort
FunctionEnd

Function un.onUninstSuccess
  ${IfNot} ${Silent}
    MessageBox MB_ICONINFORMATION|MB_OK "${PRODUCT_NAME} 已卸载！$\n$\n已删除：程序文件、deploy 中的密钥与证书。$\n$\n已保留：$\n$INSTDIR\data\workspaces（学生网盘）$\n$INSTDIR\data\assignment_attachments（作业附件）$\n$INSTDIR\deploy\backups（数据库备份）$\n$\n卸载程序不删除用户数据。如需彻底清除，请手动删除整个 $INSTDIR 目录。"
  ${EndIf}
FunctionEnd
