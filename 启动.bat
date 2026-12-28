@echo off
setlocal
chcp 936 >nul
set "SCRIPT=%~dp0视觉脚本_优化版2.ahk"
set "SETUP=%~dp0安装AHK\AutoHotkey_1.1.34.03_setup.exe"

:find_ahk
set "AHK="
if exist "%ProgramFiles%\AutoHotkey\AutoHotkeyU64.exe" set "AHK=%ProgramFiles%\AutoHotkey\AutoHotkeyU64.exe"
if not defined AHK if exist "%ProgramFiles(x86)%\AutoHotkey\AutoHotkeyU64.exe" set "AHK=%ProgramFiles(x86)%\AutoHotkey\AutoHotkeyU64.exe"
if not defined AHK if exist "%LocalAppData%\Programs\AutoHotkey\AutoHotkeyU64.exe" set "AHK=%LocalAppData%\Programs\AutoHotkey\AutoHotkeyU64.exe"
if defined AHK goto :run

if not exist "%SETUP%" (
  echo [ERROR] 未找到 AutoHotkey v1.1，也未找到包内安装包: %SETUP%
  echo 请安装 AutoHotkey v1.1（不要装 v2）后重试。
  pause
  exit /b 1
)

echo 未检测到 AutoHotkey v1.1，正在尝试静默安装...
start /wait "" "%SETUP%" /S
goto :find_ahk2

:find_ahk2
set "AHK="
if exist "%ProgramFiles%\AutoHotkey\AutoHotkeyU64.exe" set "AHK=%ProgramFiles%\AutoHotkey\AutoHotkeyU64.exe"
if not defined AHK if exist "%ProgramFiles(x86)%\AutoHotkey\AutoHotkeyU64.exe" set "AHK=%ProgramFiles(x86)%\AutoHotkey\AutoHotkeyU64.exe"
if not defined AHK if exist "%LocalAppData%\Programs\AutoHotkey\AutoHotkeyU64.exe" set "AHK=%LocalAppData%\Programs\AutoHotkey\AutoHotkeyU64.exe"
if defined AHK goto :run

echo 静默安装失败（可能需要管理员权限）。即将打开安装界面，请完成安装后重新双击 启动.bat。
start /wait "" "%SETUP%"
pause
exit /b 1

:run
start "" "%AHK%" "%SCRIPT%"
