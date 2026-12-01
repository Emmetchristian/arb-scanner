#!/bin/bash
# Double-click to start. First run installs what it needs (about a minute).
cd "$(dirname "$0")"
PY=$(command -v python3)
if [ -z "$PY" ]; then echo "Python 3 isn't installed. Get it from https://www.python.org/downloads/ then try again."; read -p "Press Enter to close"; exit 1; fi
if [ ! -d .venv ]; then echo "First-time setup…"; "$PY" -m venv .venv || { read -p "Setup failed. Press Enter to close"; exit 1; }; fi
source .venv/bin/activate
pip install -q --disable-pip-version-check -r requirements.txt || { read -p "Install failed. Press Enter to close"; exit 1; }
python app.py "$@"
