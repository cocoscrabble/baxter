#!/usr/bin/env bash
# Seed a throwaway database, serve it, and capture every page.
#
#   tools/ui-sweep/run.sh [out-dir]      (default: tools/ui-sweep/out)
#
# The database and server are this script's own: a temp SQLite file and a
# runserver on $PORT (default 8017), stopped on exit. The dev db.sqlite3 and
# any server on :8000 are never touched. See plans/PLAN_UI_COMPONENTS.md,
# phase 0.
set -euo pipefail

cd "$(dirname "$0")/../.."
OUT="${1:-tools/ui-sweep/out}"
PORT="${PORT:-8017}"
WORK="$(mktemp -d)"
PY="$(uv run python -c 'import sys; print(sys.executable)')"

export DATABASE_URL="sqlite:///$WORK/sweep.db"
# Static files are served by runserver only in debug.
export DEBUG=True

SERVER=""
cleanup() {
    if [ -n "$SERVER" ]; then kill "$SERVER" 2>/dev/null || true; fi
    rm -rf "$WORK"
}
trap cleanup EXIT

if ss -ltn "sport = :$PORT" | grep -q LISTEN; then
    echo "port $PORT is in use; set PORT to a free one" >&2
    exit 1
fi

"$PY" manage.py migrate -v0
"$PY" tools/ui-sweep/seed.py "$WORK/pages.json"

# One process (not via uv's wrapper), so $! is the server itself.
"$PY" manage.py runserver "127.0.0.1:$PORT" --noreload >"$WORK/server.log" 2>&1 &
SERVER=$!
for _ in $(seq 50); do
    if ss -ltn "sport = :$PORT" | grep -q LISTEN; then break; fi
    sleep 0.2
done

rm -rf "$OUT"
node tools/ui-sweep/sweep.js "http://127.0.0.1:$PORT" "$WORK/pages.json" "$OUT"
cp "$WORK/server.log" "$OUT/server.log"
if grep -q '" 500 ' "$WORK/server.log"; then
    echo "server errors (tracebacks in $OUT/server.log):" >&2
    grep '" 500 ' "$WORK/server.log" >&2
fi
