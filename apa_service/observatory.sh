#!/usr/bin/env bash
# APA Mode — legislative Observatory refresh (procedures store) from official EP Open Data.
# Runs every ~3 days (procedures change slowly). Re-ingests the current year's
# procedures with idempotent upsert (updates stage/events/documents). For the
# one-time historical backfill use an explicit window:
#   APA_SINCE=2024-07-16 ./apa_service/observatory.sh
# Shares the ingest flock so it never overlaps a vote/speech refresh or a backfill.
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT="$(cd "$DIR/.." && pwd)"
INDEX_DIR="$DIR/index"
LOCK="$INDEX_DIR/.ingest.lock"
LOG="$INDEX_DIR/observatory.log"
mkdir -p "$INDEX_DIR"

SINCE="${APA_SINCE:-$(date +%Y)-01-01}"

exec 9>"$LOCK"
if ! flock -n 9; then
  echo "$(date -Is) observatory: another ingest/refresh is running — skipping." | tee -a "$LOG"
  exit 0
fi

cd "$PROJECT"
# shellcheck disable=SC1091
source .venv/bin/activate 2>/dev/null || true

echo "$(date -Is) observatory: official EP procedures since ${SINCE}" | tee -a "$LOG"
APA_OPENDATA_MIN_INTERVAL="${APA_OPENDATA_MIN_INTERVAL:-0.2}" \
  python -u -m apa_service.ingest_opendata --procedures-only --since "$SINCE" 2>&1 | tee -a "$LOG"
echo "$(date -Is) observatory: done" | tee -a "$LOG"
