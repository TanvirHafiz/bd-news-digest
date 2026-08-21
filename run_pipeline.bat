@echo off
cd /d "%~dp0"
echo ---- %date% %time% ---- >> data\pipeline_run.log

rem Ollama is required for summarization (Phase 6). This task runs unattended,
rem so it cannot rely on someone having started Ollama by hand first.
rem Always attempt to start it: if it's already running (most likely the
rem Ollama desktop tray app, which auto-starts at login and normally wins
rem port 11434 first), this second "serve" just fails fast on the bound
rem port and does nothing harmful. If nothing else is running, THIS
rem instance becomes the real server, so it needs the same OLLAMA_MODELS
rem directory the tray app uses — otherwise it can't see bge-m3/
rem mistral-small3.2, which live there, not in Ollama's default location.
rem (Found the hard way: the tray app was configured for F:\Ollama Models
rem before this project touched the machine; a plain "ollama serve" with
rem no OLLAMA_MODELS set defaults elsewhere and can't see those models,
rem so every summarization call 404'd.)
rem "ping" (not "timeout") is the delay primitive here since "timeout" can
rem resolve to an incompatible binary depending on PATH ordering.
set "OLLAMA_MODELS=F:\Ollama Models"
start "" /min "C:\Users\steam\AppData\Local\Programs\Ollama\ollama.exe" serve >> data\ollama_serve.log 2>&1

for /L %%i in (1,1,15) do (
  curl -s -o nul -m 2 http://localhost:11434/api/tags && goto :ollama_ready
  ping -n 3 127.0.0.1 > nul
)
echo WARNING: Ollama did not respond after waiting. Proceeding anyway. >> data\pipeline_run.log
:ollama_ready

rem NOTE: this script is used by the unattended 7:30am scheduled task.
rem It must never block on user input (no "pause", no interactive prompts) —
rem a blocked scheduled task hangs silently forever with no digest produced
rem and no error either. For a version that shows live progress and waits
rem for a keypress at the end, use run_pipeline_manual.bat instead.
".venv\Scripts\python.exe" -m src.pipeline >> data\pipeline_run.log 2>&1
