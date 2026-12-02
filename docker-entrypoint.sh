#!/bin/sh
set -eu

DB="${LEDGER_DB:-/data/ledger.sqlite3}"
SAMPLES="${SAMPLE_DIR:-/app/samples}"

mkdir -p "$(dirname "$DB")"
/usr/local/bin/python -m app.cli seed --db "$DB" --samples "$SAMPLES" --if-empty

exec /usr/local/bin/gunicorn \
    --workers 1 \
    --threads 8 \
    --timeout 120 \
    --bind 0.0.0.0:8000 \
    app.main:app
