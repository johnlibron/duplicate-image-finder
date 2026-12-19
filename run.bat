@echo off
REM Sets up (if needed) a local virtual environment and runs Duplicate Image Finder.
cd /d "%~dp0"

if not exist venv (
    echo Creating virtual environment in .\venv ...
    python -m venv venv
    echo Installing dependencies ...
    venv\Scripts\pip install --upgrade pip -q
    venv\Scripts\pip install -r requirements.txt
)

venv\Scripts\python app.py
