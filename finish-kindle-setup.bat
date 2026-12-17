@echo off
setlocal
cd /d "%~dp0" || exit /b 1
if not exist ".env" copy /-y ".env.example" ".env" >nul
echo Enter the Kindle IPv4 address and your SSH key path or password in Notepad.
echo Save the file, then return here with the Kindle awake and SFTP ready.
start "" notepad.exe "%~dp0.env"
pause
".venv\Scripts\python.exe" -B scribe_client.py --probe
if errorlevel 1 goto failed
echo Downloading first snapshot...
".venv\Scripts\python.exe" -B -c "from scribe_client import Scribe; import sys; result=Scribe().sync(); print(result); sys.exit(result['result']!='ok')"
if errorlevel 1 goto failed
echo Snapshot ready. If the MCP server is stopped, run start-kindle-scribe-tool.bat.
pause
exit /b 0
:failed
echo Setup incomplete. Check the Kindle address, credentials, host key and SFTP service.
pause
exit /b 1
