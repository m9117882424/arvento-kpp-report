#!/usr/bin/env bash
set -Eeuo pipefail
[[ -r /etc/default/arvento-report ]] && . /etc/default/arvento-report
ROOT="${ARVENTO_ROOT:-/opt/arvento_report}"
TIMEOUT="${HISTORY_GUARD_TIMEOUT_SECONDS:-5400}"
DAYS="${HISTORY_GUARD_LOOKBACK_DAYS:-3}"
[[ "$DAYS" =~ ^[0-9]+$ ]] && (( DAYS >= 1 && DAYS <= 31 )) || exit 1
COMPOSE=(docker compose --project-directory "$ROOT" -f "$ROOT/docker-compose.server.yml")
# Same lock order as sync/cache and backup. Never overlap a repair with ingestion.
exec 9>/run/arvento-sync-and-cache.lock
flock -w 600 9 || { echo 'HISTORY_GUARD: pipeline lock timeout' >&2; exit 1; }
exec 8>/run/arvento-consolidated-cache.lock
flock -w 600 8 || { echo 'HISTORY_GUARD: cache lock timeout' >&2; exit 1; }
echo "HISTORY_GUARD: checking $DAYS closed Istanbul days; additive repair enabled"
timeout --signal=TERM --kill-after=60 "$TIMEOUT" \
    "${COMPOSE[@]}" run --rm --no-deps \
    -v "$ROOT/arvento_history_guard.py:/app/arvento_history_guard.py:ro" \
    -v "$ROOT/deploy/arvento-fast-nightly-cache.py:/tmp/arvento-fast-nightly-cache.py:ro" \
    report-portal python -B arvento_history_guard.py --days "$DAYS" --repair \
    --cache-script /tmp/arvento-fast-nightly-cache.py
