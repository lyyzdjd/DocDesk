@echo off
setlocal
chcp 65001 >nul
"%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -ExecutionPolicy Bypass -File "%~dp0app\launch.ps1" install %*
set "rc=%errorlevel%"
if "%~1"=="" pause
exit /b %rc%
