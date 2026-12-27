@echo off
setlocal
pushd "%~dp0" || exit /b 1
call start.bat -Page forecast
set "rc=%errorlevel%"
if not "%rc%"=="0" pause
popd
exit /b %rc%
