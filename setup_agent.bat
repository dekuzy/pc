@echo off
setlocal
cd /d %~dp0

if exist .venv-agent\Scripts\python.exe (
  .venv-agent\Scripts\python.exe agent.py --setup
) else (
  echo First run install_agent.bat
  pause
)
endlocal
