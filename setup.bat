@echo off
setlocal
pushd "%~dp0" || exit /b 1
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0setup.ps1" %*
set "rc=%errorlevel%"
popd
if not "%rc%"=="0" pause
exit /b %rc%
