@echo off
setlocal
cd /d "%~dp0"
start "" "%~dp0.venv\Scripts\pythonw.exe" -E -B "%~dp0media_app.py"
