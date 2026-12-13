@echo off
setlocal
cd /d "%~dp0"
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0install_windows.ps1" %*
set "VOICE_INSTALL_EXIT=%errorlevel%"
if not "%VOICE_INSTALL_EXIT%"=="0" pause
exit /b %VOICE_INSTALL_EXIT%
