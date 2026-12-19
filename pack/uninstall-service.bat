@echo off
setlocal enabledelayedexpansion

cd /d "%~dp0"

REM 终审修复：管理员权限检查——非提权运行时 nssm remove / sc delete 报
REM Access denied，原实现不中断且结尾仍打印 [OK]
net session >nul 2>&1
if not "%errorlevel%"=="0" (
    echo [ERROR] Please run this script as Administrator.
    echo        Right-click -^> Run as administrator.
    %SystemRoot%\System32\timeout.exe /t 5 /nobreak >nul
    exit /b 1
)

echo ============================================================
echo   AI Teaching Platform V6.4.1 - 服务卸载脚本
echo   Copyright (c) 2026 YINJUN
echo ============================================================
echo.

REM Check if service exists
sc query AI-Teaching-Backend >nul 2>&1
if errorlevel 1 (
    echo [INFO] Service AI-Teaching-Backend not found.
    echo        No service to uninstall.
    %SystemRoot%\System32\timeout.exe /t 5 /nobreak >nul
    exit /b 0
)

echo [INFO] Stopping service AI-Teaching-Backend...
net stop AI-Teaching-Backend >nul 2>&1
if errorlevel 1 (
    echo [WARN] Service may already be stopped.
)

echo [INFO] Removing service AI-Teaching-Backend...
set "NSSM=%~dp0nssm.exe"
if exist "%NSSM%" (
    "%NSSM%" remove AI-Teaching-Backend confirm
) else (
    sc delete AI-Teaching-Backend
)
if errorlevel 1 (
    echo [ERROR] Service removal FAILED ^(errorlevel %errorlevel%^). Please check the log above.
    %SystemRoot%\System32\timeout.exe /t 5 /nobreak >nul
    exit /b 1
)

rem 终审十七批（P3）：同步删除防火墙入站规则——install-service.bat / setup.nsi
rem 注册时会放行 8000 端口，卸载不清理则残留攻击面（手动注册→手动卸载路径）
echo [INFO] Removing firewall inbound rule (AI Teaching Platform Backend)...
netsh advfirewall firewall delete rule name="AI Teaching Platform Backend" >nul 2>&1

echo [OK] Service removed successfully.
echo.
echo ============================================================
%SystemRoot%\System32\timeout.exe /t 5 /nobreak >nul