#!/bin/sh
# Sends this Linux system's Claude Code usage to the central report every 5 minutes, with a systemd timer.
#
#   python3 central_sync.py --setup https://report.example.ir KEY   (once, from the repository folder)
#   sh central/install-linux-sync.sh                                (registers and starts the timer)
#   sh central/install-linux-sync.sh --remove
#
# Run as root (or with sudo), it installs a system timer that runs as the user who owns the repository folder, so it
# reads that user's ~/.claude; as another user, a user timer (which runs only while that user is logged in, unless
# `loginctl enable-linger` is set for them). Desktop alerts and the local viewer are Windows-only; this sends only.
set -e
DIR=$(cd "$(dirname "$0")/.." && pwd)
NAME=claudepulse-sync
OLD=claude-usage-radar-sync  # the timer's name until 2026-10-23; removed when found
if [ "$(id -u)" = 0 ]; then
    UNITS=/etc/systemd/system; SC="systemctl"; WANTED=timers.target
    RUN_AS="User=$(stat -c %U "$DIR")"
else
    UNITS="$HOME/.config/systemd/user"; SC="systemctl --user"; WANTED=timers.target
    RUN_AS=""
fi

for N in $OLD; do
    [ -f "$UNITS/$N.timer" ] || continue
    $SC disable --now "$N.timer" 2>/dev/null || true
    rm -f "$UNITS/$N.service" "$UNITS/$N.timer"
    echo "removed the old $N"
done

if [ "$1" = "--remove" ]; then
    $SC disable --now "$NAME.timer" 2>/dev/null || true
    rm -f "$UNITS/$NAME.service" "$UNITS/$NAME.timer"
    $SC daemon-reload
    echo "removed $NAME"
    exit 0
fi

[ -f "$DIR/data/central.json" ] || { echo "not connected yet: run  python3 central_sync.py --setup URL KEY  first"; exit 1; }
PY=$(command -v python3) || { echo "python3 not found"; exit 1; }
mkdir -p "$UNITS"

cat > "$UNITS/$NAME.service" <<EOF
[Unit]
Description=Send Claude Code usage to the central report (ClaudePulse)
After=network-online.target

[Service]
Type=oneshot
$RUN_AS
WorkingDirectory=$DIR
ExecStart=$PY $DIR/central_sync.py --quiet
TimeoutStartSec=10min
EOF

cat > "$UNITS/$NAME.timer" <<EOF
[Unit]
Description=Every 5 minutes: send Claude Code usage to the central report

[Timer]
OnBootSec=2min
OnUnitActiveSec=5min
Unit=$NAME.service

[Install]
WantedBy=$WANTED
EOF

$SC daemon-reload
$SC enable --now "$NAME.timer"
echo "registered $NAME.timer (every 5 minutes); first run in a moment. Log: $DIR/data/run-log.txt"
$SC start "$NAME.service" || true
tail -n 1 "$DIR/data/run-log.txt" 2>/dev/null || true
