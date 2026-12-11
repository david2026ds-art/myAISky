#!/usr/bin/env bash
# myAISky - FastAPI backend launcher (macOS / Linux)
set -e
cd "$(dirname "$0")"

if [ ! -x .venv/bin/python ]; then
  echo "[1/3] Creating virtual environment .venv ..."
  python3 -m venv .venv
fi

echo "[2/3] Installing requirements ..."
.venv/bin/python -m pip install -q --disable-pip-version-check -r requirements.txt

echo "[3/3] Starting myAISky server ..."
echo "  Dashboard : http://127.0.0.1:8000"
echo "  API Docs  : http://127.0.0.1:8000/docs"
echo "  Stop      : Ctrl + C"
exec .venv/bin/python -m uvicorn backend.main:app --reload --host 127.0.0.1 --port 8000
