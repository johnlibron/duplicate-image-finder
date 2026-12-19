#!/usr/bin/env bash
# macOS / Linux counterpart of move_cached_duplicates.bat.
# Double-click it in Finder to run interactively (it asks for a destination
# folder and keeps the window open at the end), or run it with the same
# arguments as the .py file, e.g.:
#   ./move_cached_duplicates.command --dest "/Volumes/Backup/DuplicatesToReview" --dry-run
DIR="$(cd "$(dirname "$0")" && pwd)"

# Uses the app's venv Python if it exists, otherwise python3 on PATH (the
# script only needs the standard library).
if [ -x "$DIR/venv/bin/python" ]; then
  PY="$DIR/venv/bin/python"
elif command -v python3 >/dev/null 2>&1; then
  PY=python3
else
  echo "python3 was not found. Install Python 3.9 or newer, then try again."
  exit 1
fi

# No cd: a relative --dest stays relative to where you ran this from.
"$PY" "$DIR/move_cached_duplicates.py" "$@"
status=$?

# Double-clicked (no arguments, attached to a terminal): keep the summary on
# screen, like the .bat's "pause".
if [ $# -eq 0 ] && [ -t 0 ]; then
  read -r -p "Press Return to close this window..." _
fi
exit $status
