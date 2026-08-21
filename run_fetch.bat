@echo off
cd /d "%~dp0"
echo ---- %date% %time% ---- >> data\fetch_run.log
".venv\Scripts\python.exe" -m src.fetch >> data\fetch_run.log 2>&1
