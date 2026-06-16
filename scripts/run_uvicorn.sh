#!/usr/bin/env bash
set -euo pipefail

# Start the MongoDB RAG FastAPI service with uvicorn.
#
# Usage:
#   ./scripts/run_uvicorn.sh
#   HOST=127.0.0.1 PORT=8080 RELOAD=false ./scripts/run_uvicorn.sh
#
# Environment variables:
#   HOST   bind host, default: 0.0.0.0
#   PORT   bind port, default: 8000
#   RELOAD enable uvicorn --reload, default: true

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
cd "${REPO_ROOT}"

if [[ ! -f ".env" ]]; then
  echo "ERROR: .env not found. Copy .env.example to .env and configure MONGODB_URI/DB_NAME first." >&2
  exit 1
fi

if [[ -d ".venv" ]]; then
  # shellcheck disable=SC1091
  source ".venv/bin/activate"
fi

HOST="${HOST:-0.0.0.0}"
PORT="${PORT:-8000}"
RELOAD="${RELOAD:-true}"

args=(app:app --host "${HOST}" --port "${PORT}")
if [[ "${RELOAD}" == "true" || "${RELOAD}" == "1" || "${RELOAD}" == "yes" ]]; then
  args+=(--reload)
fi

echo "Starting uvicorn on http://${HOST}:${PORT}"
echo "API docs: http://localhost:${PORT}/docs"
exec uvicorn "${args[@]}"
