#!/usr/bin/env bash
# Install the incremental refreshes as user-level systemd timers.
# Portable: the unit files are generated from this checkout's paths and the
# interpreter you point at via $PYTHON (default: ./.venv/bin/python or python3).
#
#   ./apa_service/install_refresh_timer.sh
#
# Two timers are created:
#   - aipa-refresh.timer      daily   -> votes + legislation + speeches (recent window)
#   - aipa-observatory.timer  ~3 days -> legislative procedures store
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"     # .../apa_service
PROJECT="$(cd "$DIR/.." && pwd)"                         # repo root
UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
mkdir -p "$UNIT_DIR"

cat > "$UNIT_DIR/aipa-refresh.service" <<EOF
[Unit]
Description=AIPA EP Open Data incremental refresh (votes/legislation/speeches)

[Service]
Type=oneshot
WorkingDirectory=$PROJECT
Environment=APA_LOOKBACK_DAYS=21
Environment=APA_OPENDATA_MIN_INTERVAL=0.25
ExecStart=$DIR/refresh.sh
EOF

cat > "$UNIT_DIR/aipa-refresh.timer" <<EOF
[Unit]
Description=Run AIPA incremental refresh daily

[Timer]
OnBootSec=15min
OnCalendar=*-*-* 21:30:00
RandomizedDelaySec=45min
Persistent=true
Unit=aipa-refresh.service

[Install]
WantedBy=timers.target
EOF

cat > "$UNIT_DIR/aipa-observatory.service" <<EOF
[Unit]
Description=AIPA EP legislative Observatory refresh (procedures)

[Service]
Type=oneshot
WorkingDirectory=$PROJECT
Environment=APA_OPENDATA_MIN_INTERVAL=0.2
ExecStart=$DIR/observatory.sh
EOF

cat > "$UNIT_DIR/aipa-observatory.timer" <<EOF
[Unit]
Description=Run AIPA legislative Observatory refresh every ~3 days

[Timer]
OnBootSec=20min
OnUnitActiveSec=3d
RandomizedDelaySec=60min
Persistent=true
Unit=aipa-observatory.service

[Install]
WantedBy=timers.target
EOF

systemctl --user daemon-reload
systemctl --user enable --now aipa-refresh.timer
systemctl --user enable --now aipa-observatory.timer

echo "Installed aipa-refresh.timer (daily) + aipa-observatory.timer (every ~3 days)"
systemctl --user list-timers 'aipa-*' --no-pager
echo
echo "Logs:  tail -f $DIR/index/refresh.log   |   tail -f $DIR/index/observatory.log"
