#!/usr/bin/env bash
# myAISky - backend server launcher (macOS / Linux)
cd "$(dirname "$0")"
[ -f .venv/bin/activate ] && source .venv/bin/activate
python -m uvicorn backend.main:app --reload --host 127.0.0.1 --port 8000
