#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BACKEND_DIR="$ROOT_DIR/backend"
FRONTEND_DIR="$ROOT_DIR/frontend"
VENV_DIR="${FINENGINE_VENV_DIR:-$BACKEND_DIR/.venv}"
PYTHON_BIN="$VENV_DIR/bin/python"
HOST="${FINENGINE_API_HOST:-127.0.0.1}"
PORT="${FINENGINE_API_PORT:-8000}"
HEALTH_URL="http://${HOST}:${PORT}/health"

unset PYTHONPATH
export PYTHONDONTWRITEBYTECODE=1

BACKEND_PID=""
FRONTEND_PID=""

cleanup() {
    local exit_code=$?
    trap - SIGINT SIGTERM EXIT
    if [ -n "$FRONTEND_PID" ] && kill -0 "$FRONTEND_PID" 2>/dev/null; then
        echo "[run.sh] Stopping Next.js frontend (PID $FRONTEND_PID)..."
        kill "$FRONTEND_PID" 2>/dev/null || true
    fi
    if [ -n "$BACKEND_PID" ] && kill -0 "$BACKEND_PID" 2>/dev/null; then
        echo "[run.sh] Stopping FastAPI backend (PID $BACKEND_PID)..."
        kill "$BACKEND_PID" 2>/dev/null || true
    fi
    wait "$FRONTEND_PID" 2>/dev/null || true
    wait "$BACKEND_PID" 2>/dev/null || true
    exit "$exit_code"
}

trap cleanup SIGINT SIGTERM EXIT

# 1. Verify Python virtual environment
if [ ! -x "$PYTHON_BIN" ]; then
    echo "[run.sh] ERROR: Python venv not found at $VENV_DIR" >&2
    echo "[run.sh] Create it first (e.g. cd backend && uv sync --dev)." >&2
    exit 1
fi

if ! "$PYTHON_BIN" -c "import uvicorn" >/dev/null 2>&1; then
    echo "[run.sh] ERROR: uvicorn not importable in $VENV_DIR" >&2
    exit 1
fi

# 2. Build Rust finengine-core extension if not importable
if ! "$PYTHON_BIN" -c "import finengine_core" >/dev/null 2>&1; then
    echo "[run.sh] finengine_core not importable; attempting Rust build..."
    CRATE_DIR="$BACKEND_DIR/crates/finengine-core"
    if [ -d "$CRATE_DIR" ]; then
        if [ -x "$VENV_DIR/bin/maturin" ]; then
            (cd "$CRATE_DIR" && "$VENV_DIR/bin/maturin" develop --release)
        elif command -v maturin >/dev/null 2>&1; then
            (cd "$CRATE_DIR" && VIRTUAL_ENV="$VENV_DIR" maturin develop --release)
        else
            echo "[run.sh] WARNING: maturin not found; continuing with Python fallback." >&2
        fi
    fi
fi

# 3. Verify frontend/node_modules
if [ ! -d "$FRONTEND_DIR/node_modules" ]; then
    if command -v bun >/dev/null 2>&1; then
        echo "[run.sh] frontend/node_modules missing; running bun install..."
        (cd "$FRONTEND_DIR" && bun install)
    else
        echo "[run.sh] ERROR: frontend/node_modules missing and bun is not installed." >&2
        exit 1
    fi
fi

# 4. Start FastAPI backend
echo "[run.sh] Starting FastAPI backend on http://${HOST}:${PORT}..."
(
    cd "$BACKEND_DIR"
    exec "$PYTHON_BIN" -m uvicorn main:app --host "$HOST" --port "$PORT"
) &
BACKEND_PID=$!

# 5. Poll /health endpoint until ready
echo "[run.sh] Polling $HEALTH_URL..."
READY=0
for _ in $(seq 1 60); do
    if ! kill -0 "$BACKEND_PID" 2>/dev/null; then
        echo "[run.sh] ERROR: FastAPI backend exited prematurely." >&2
        exit 1
    fi
    if command -v curl >/dev/null 2>&1; then
        if curl -fsS --max-time 2 "$HEALTH_URL" >/dev/null 2>&1; then
            READY=1
            break
        fi
    else
        if "$PYTHON_BIN" -c "import urllib.request; urllib.request.urlopen('$HEALTH_URL', timeout=2)" >/dev/null 2>&1; then
            READY=1
            break
        fi
    fi
    sleep 0.5
done

if [ "$READY" -ne 1 ]; then
    echo "[run.sh] ERROR: Backend failed to pass health check at $HEALTH_URL" >&2
    exit 1
fi
echo "[run.sh] Backend healthy at $HEALTH_URL"

# 6. Start Next.js frontend
echo "[run.sh] Starting Next.js frontend..."
(
    cd "$FRONTEND_DIR"
    exec bun run dev
) &
FRONTEND_PID=$!

wait "$BACKEND_PID" "$FRONTEND_PID"
