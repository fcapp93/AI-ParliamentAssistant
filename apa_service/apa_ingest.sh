#!/usr/bin/env bash
# APA Mode — full ingest from the OFFICIAL EP Open Data API (data.europarl.europa.eu):
# current-term (10th) MEPs + plenary roll-call votes since 2024-07-16.
# Single official source — no HowTheyVote, no scraping. flock-guarded.
#
#   ./apa_service/apa_ingest.sh --rebuild        # full rebuild (first time)
#   ./apa_service/apa_ingest.sh --votes-only     # just refresh votes
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT="$(cd "$DIR/.." && pwd)"
INDEX_DIR="$DIR/index"
LOCK="$INDEX_DIR/.ingest.lock"
LOG="$INDEX_DIR/ingest.log"
mkdir -p "$INDEX_DIR"

exec 9>"$LOCK"
if ! flock -n 9; then
  echo "$(date -Is) APA ingest already running — skipping this run." | tee -a "$LOG"
  exit 0
fi

cd "$PROJECT"
# shellcheck disable=SC1091
source .venv/bin/activate 2>/dev/null || true

echo "$(date -Is) APA ingest start (official EP Open Data) args=$*" | tee -a "$LOG"
python -m apa_service.ingest_opendata "$@" 2>&1 | tee -a "$LOG"
echo "$(date -Is) APA ingest done" | tee -a "$LOG"
