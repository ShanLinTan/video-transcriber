@echo off
setlocal
cd /d "%~dp0"
"%~dp0.venv\Scripts\python.exe" -E -B "%~dp0download.py"
set "download_exit=%ERRORLEVEL%"
echo.
pause
exit /b %download_exit%
