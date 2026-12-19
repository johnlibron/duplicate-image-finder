#!/usr/bin/env bash
# Sets up (if needed) a local virtual environment and runs Duplicate Image Finder.
set -e
cd "$(dirname "$0")"

if [ ! -d "venv" ]; then
  echo "Creating virtual environment in ./venv ..."
  python3 -m venv venv
  echo "Installing dependencies ..."
  ./venv/bin/pip install --upgrade pip -q
  ./venv/bin/pip install -r requirements.txt
fi

exec ./venv/bin/python app.py
