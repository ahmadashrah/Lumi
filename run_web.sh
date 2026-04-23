#!/usr/bin/env bash
set -e
cd "$(dirname "$0")"

if [ ! -d .venv ]; then
  echo "Creating virtualenv..."
  python3 -m venv .venv
fi

# shellcheck disable=SC1091
source .venv/bin/activate
pip install -q -r requirements.txt

if [ -f .env ]; then
  set -a
  # shellcheck disable=SC1091
  source .env
  set +a
fi

if [ -z "${GEMINI_API_KEY:-}" ] && [ -z "${GOOGLE_API_KEY:-}" ]; then
  echo "WARNING: GEMINI_API_KEY is not set — set it in .env or export it before running."
  echo "         Get a key at https://aistudio.google.com/app/apikey"
fi

export PORT="${PORT:-5050}"
export HOST="${HOST:-127.0.0.1}"
exec python app.py
