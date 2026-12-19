@echo off
REM Sets up (if needed) a local virtual environment and runs Duplicate Image Finder.
cd /d "%~dp0"

if exist venv if not exist venv\Scripts\python.exe (
    REM e.g. the folder was copied from a Mac, where the venv has bin/python
    echo .\venv was created on a different operating system ^(there is no venv\Scripts\python.exe^).
    echo Move or delete the venv folder, then run this script again.
    pause
    exit /b 1
)

if not exist venv\Scripts\python.exe (
    where python >nul 2>nul
    if errorlevel 1 (
        echo Python was not found on PATH. Install Python 3.9 or newer from python.org
        echo ^(tick "Add python.exe to PATH"^), then run this script again.
        pause
        exit /b 1
    )
    echo Creating virtual environment in .\venv ...
    python -m venv venv
)

REM Also covers a first install that was interrupted part-way.
venv\Scripts\python -c "import flask, PIL, imagehash, pillow_heif" >nul 2>nul
if errorlevel 1 (
    echo Installing dependencies ...
    venv\Scripts\python -m pip install --upgrade pip -q
    venv\Scripts\python -m pip install -r requirements.txt
)

venv\Scripts\python app.py
