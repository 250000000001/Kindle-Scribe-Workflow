@echo off
setlocal
cd /d "%~dp0"
title Kindle Scribe MCP (Port 8111)
start "" "%~dp0.venv\Scripts\pythonw.exe" "%~dp0scripts\refresh_scribe_display.py" --watch
:restart
".venv\Scripts\python.exe" server.py
echo Server exited. Restarting in 5 seconds. Press Ctrl+C to stop.
timeout /t 5 /nobreak >nul
goto restart
