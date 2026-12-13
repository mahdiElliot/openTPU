@echo off
setlocal
cd /d "%~dp0"
if not exist ".venv-voice\Scripts\python.exe" (
  echo Run install_windows.cmd first.
  exit /b 1
)
if not defined OMP_NUM_THREADS set "OMP_NUM_THREADS=2"
if not defined MKL_NUM_THREADS set "MKL_NUM_THREADS=2"
".venv-voice\Scripts\python.exe" -X faulthandler -u -m tools.zu3eg.voice_client %*
exit /b %errorlevel%
