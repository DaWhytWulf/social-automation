@echo off
rem Starts the dashboard and the worker. Keep it running so posts go out.
cd /d "%~dp0"
start "" "D:\Claude\Claude Code Skills\tools\social-automation\venv\Scripts\pythonw.exe" -m socialauto serve
