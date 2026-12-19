#!/usr/bin/env bash
# Sets up (if needed) a local virtual environment and runs Duplicate Image Finder.
set -e
cd "$(dirname "$0")"

PY=./venv/bin/python

if [ -d venv ] && [ ! -x "$PY" ]; then
  # e.g. the folder was copied from Windows, where the venv has Scripts\python.exe
  echo "./venv was created on a different operating system (there is no venv/bin/python)."
  echo "Move or delete it, then run this script again:  rm -rf venv && ./run.sh"
  exit 1
fi

if [ ! -x "$PY" ]; then
  if ! command -v python3 >/dev/null 2>&1; then
    echo "python3 was not found. Install Python 3.9 or newer, then run this script again."
    exit 1
  fi
  echo "Creating virtual environment in ./venv ..."
  python3 -m venv venv
fi

# Also covers a first install that was interrupted part-way.
if ! "$PY" -c "import flask, PIL, imagehash, pillow_heif" >/dev/null 2>&1; then
  echo "Installing dependencies ..."
  "$PY" -m pip install --upgrade pip -q
  "$PY" -m pip install -r requirements.txt
fi

exec "$PY" app.py
