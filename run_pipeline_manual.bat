@echo off
cd /d "%~dp0"
echo ---- %date% %time% (manual run) ---- >> data\pipeline_run.log

rem If this ends up being the real server (tray app not running), it needs
rem the same models directory the tray app uses.
set "OLLAMA_MODELS=F:\Ollama Models"
start "" /min "C:\Users\steam\AppData\Local\Programs\Ollama\ollama.exe" serve >> data\ollama_serve.log 2>&1

echo Waiting for Ollama to be ready...
for /L %%i in (1,1,15) do (
  curl -s -o nul -m 2 http://localhost:11434/api/tags && goto :ollama_ready
  ping -n 3 127.0.0.1 > nul
)
echo WARNING: Ollama did not respond after waiting. Proceeding anyway.
:ollama_ready

echo.
echo Running pipeline (fetch, filter, extract, cluster, score, summarize, render)...
echo This takes roughly 15-25 minutes. Progress is shown below AND saved to data\pipeline_run.log.
echo Do not close this window until it prints "Pipeline finished".
echo.

rem Tee output to both this console AND the log file, so you can watch it
rem actually working instead of staring at a window that looks frozen.
powershell -NoProfile -Command "& '.venv\Scripts\python.exe' -m src.pipeline 2>&1 | Tee-Object -FilePath 'data\pipeline_run.log' -Append"

echo.
echo Done. Open output\site\index.html to read today's digest.
echo Press any key to close this window.
pause > nul
