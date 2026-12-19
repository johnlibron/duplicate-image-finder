#!/usr/bin/env bash
# macOS: double-click this in Finder to start Duplicate Image Finder.
# It opens a Terminal window and does exactly what ./run.sh does (first run
# sets up ./venv). The app runs until you close that window or press Ctrl+C.
# Windows: use run.bat instead.
exec "$(cd "$(dirname "$0")" && pwd)/run.sh"
