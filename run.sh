#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
project_dir="$(pwd -P)"
python_bin=".venv/bin/python"
if [ -f ".venv/Scripts/python.exe" ] || [[ "${OS:-}" == "Windows_NT" ]]; then
  python_bin=".venv/Scripts/python.exe"
fi

if [ ! -f ".venv/radar-project-root" ] || [ "$(cat .venv/radar-project-root)" != "$project_dir" ] ||
   [ requirements.txt -nt ".venv/radar-project-root" ] || ! "$python_bin" -c 'import fastapi, httpx, playwright' 2>/dev/null; then
  echo "Setting up Python dependencies..."
  if command -v uv >/dev/null 2>&1; then
    if [ ! -f ".venv/radar-project-root" ] || [ "$(cat .venv/radar-project-root)" != "$project_dir" ]; then
      uv venv --allow-existing --python 3.11 .venv
    fi
    uv pip install --python "$python_bin" -r requirements.txt
  else
    python3 -m venv .venv
    "$python_bin" -m pip install -r requirements.txt
  fi
  printf '%s\n' "$project_dir" > .venv/radar-project-root
fi

if [ ! -f "frontend/dist/index.html" ]; then
  echo "Building frontend dashboard..."
  (cd frontend && npm ci && npm run build)
fi

mkdir -p data/logs
if command -v ollama >/dev/null 2>&1 && ! curl -sf http://127.0.0.1:11434/api/tags >/dev/null 2>&1; then
  echo "Starting local Ollama..."
  nohup ollama serve >data/logs/ollama.log 2>&1 &
fi

exec "$python_bin" -m backend.server
