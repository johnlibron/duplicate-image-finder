@echo off
REM Windows counterpart of move_cached_duplicates.command (macOS / Linux).
REM Runs move_cached_duplicates.py using the venv's Python if it exists,
REM otherwise whatever "python" is on PATH. Double-click this to run it
REM interactively (it will prompt for a destination folder), or pass
REM arguments the same way you would to the .py file, e.g.:
REM   move_cached_duplicates.bat --dest "D:\DuplicatesToReview" --dry-run
REM No "cd": a relative --dest stays relative to where you ran this from.

if exist "%~dp0venv\Scripts\python.exe" (
    "%~dp0venv\Scripts\python.exe" "%~dp0move_cached_duplicates.py" %*
) else (
    python "%~dp0move_cached_duplicates.py" %*
)

pause
