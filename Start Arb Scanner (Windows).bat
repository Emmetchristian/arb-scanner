@echo off
cd /d "%~dp0"
where python >nul 2>nul || (echo Python isnt installed. Get it from https://www.python.org/downloads/ and tick "Add to PATH". & pause & exit /b 1)
if not exist .venv (echo First-time setup... & python -m venv .venv)
call .venv\Scripts\activate.bat
pip install -q --disable-pip-version-check -r requirements.txt
python app.py %*
pause
