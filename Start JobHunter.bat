@echo off
cd /d "%~dp0"
start "" http://localhost:8765
py server.py
if errorlevel 1 python server.py
pause
