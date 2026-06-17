#!/usr/bin/env bash
# APA Mode — incremental refresh from the OFFICIAL EP Open Data API.
# Re-pulls recent plenary roll-call votes and speeches (idempotent upsert by
# stable id). MEPs change rarely, so this job avoids the expensive profile
# traversal; run the full apa_ingest.sh to refresh MEPs. flock-guarded (shares
# the ingest lock — never overlaps a manual run).
#
#   ./apa_service/refresh.sh                  # last 21 days
#   APA_SINCE=2024-07-16 ./apa_service/refresh.sh   # explicit window / backfill
#   APA_REFRESH_SPEECHES=0 ./apa_service/refresh.sh # votes only
#   APA_REFRESH_LEGISLATION=0 ./apa_service/refresh.sh # skip dossier enrichment
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT="$(cd "$DIR/.." && pwd)"
INDEX_DIR="$DIR/index"
LOCK="$INDEX_DIR/.ingest.lock"
LOG="$INDEX_DIR/refresh.log"
mkdir -p "$INDEX_DIR"

LOOKBACK_DAYS="${APA_LOOKBACK_DAYS:-21}"
SINCE="${APA_SINCE:-$(date -d "${LOOKBACK_DAYS} days ago" +%F 2>/dev/null || date -v-"${LOOKBACK_DAYS}"d +%F)}"

exec 9>"$LOCK"
if ! flock -n 9; then
  echo "$(date -Is) refresh: an ingest/refresh is already running — skipping." | tee -a "$LOG"
  exit 0
fi

cd "$PROJECT"
# shellcheck disable=SC1091
source .venv/bin/activate 2>/dev/null || true

echo "$(date -Is) refresh: official EP votes since ${SINCE}" | tee -a "$LOG"
python -u -m apa_service.ingest_opendata --votes-only --since "$SINCE" 2>&1 | tee -a "$LOG"
if [[ "${APA_REFRESH_LEGISLATION:-1}" != "0" ]]; then
  echo "$(date -Is) refresh: official EP legislative files since ${SINCE}" | tee -a "$LOG"
  APA_OPENDATA_MIN_INTERVAL="${APA_OPENDATA_MIN_INTERVAL:-0.25}" \
    python -u -m apa_service.ingest_opendata --legislation-only --since "$SINCE" 2>&1 | tee -a "$LOG"
fi
if [[ "${APA_REFRESH_SPEECHES:-1}" != "0" ]]; then
  echo "$(date -Is) refresh: official EP speeches since ${SINCE}" | tee -a "$LOG"
  APA_OPENDATA_MIN_INTERVAL="${APA_OPENDATA_MIN_INTERVAL:-0.25}" \
    python -u -m apa_service.ingest_opendata --speeches-only --since "$SINCE" 2>&1 | tee -a "$LOG"
fi
echo "$(date -Is) refresh: done" | tee -a "$LOG"
