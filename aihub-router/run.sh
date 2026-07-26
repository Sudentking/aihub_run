#!/bin/bash
set -e
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
if [ -f "$SCRIPT_DIR/.env" ]; then
    set -a; source "$SCRIPT_DIR/.env"; set +a
fi
if [ -z "$AIHUB_PASSWORD" ]; then
    echo "ERROR: AIHUB_PASSWORD not set" >&2; exit 1
fi
exec python3 "$SCRIPT_DIR/aihub_router.py" \
    --email "${AIHUB_EMAIL:-}" \
    --password-stdin \
    --mode "${AIHUB_MODE:-balanced}" \
    --interval "${AIHUB_INTERVAL:-60}" \
    --probe-vision \
    --probe-interval "${AIHUB_PROBE_INTERVAL:-300}" \
    --json <<< "$AIHUB_PASSWORD"
