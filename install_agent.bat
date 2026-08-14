@echo off
setlocal
cd /d %~dp0

python -m venv .venv-agent
call .venv-agent\Scripts\activate
python -m pip install --upgrade pip
pip install -r requirements-agent.txt

echo.
echo Agent installation complete.
echo Next: run setup_agent.bat
pause
endlocal
