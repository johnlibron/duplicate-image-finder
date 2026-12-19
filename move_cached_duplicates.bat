@echo off
REM Runs move_cached_duplicates.py using the venv's Python if it exists,
REM otherwise whatever "python" is on PATH. Double-click this to run it
REM interactively (it will prompt for a destination folder), or pass
REM arguments the same way you would to the .py file, e.g.:
REM   move_cached_duplicates.bat --dest "D:\DuplicatesToReview" --dry-run
cd /d "%~dp0"

if exist venv\Scripts\python.exe (
    venv\Scripts\python.exe move_cached_duplicates.py %*
) else (
    python move_cached_duplicates.py %*
)

pause
