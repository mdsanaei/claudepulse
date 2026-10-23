#!/bin/sh
# Keeps the central server's backups from piling up. Every deploy leaves a copy of the code (app.bak-<date>-<what>),
# and changes to the data leave copies of the ledger and the settings files beside them in data/; this removes all but
# the newest few of each kind, so a rollback is still possible but the disk does not fill.
#
#   sh prune-backups.sh DIR              prune now; DIR is the folder holding compose.yml, app/ and data/
#   sh prune-backups.sh -n DIR           only list what would be removed
#   sh prune-backups.sh --install DIR    as root: a daily systemd timer that runs it on DIR
#   sh prune-backups.sh --remove         remove that timer
#
# What is kept:
#   app.bak-*, compose.yml.bak-*           the newest KEEP (3)
#   data/<file>.bak-* (json settings)      the newest KEEP of each file
#   data/central-ledger.sqlite.bak-*       the newest one, and only while it is younger than LEDGER_DAYS (30) days
#   data/viewer-cache.pickle.old*          none older than 2 days (the cache is rebuilt anyway)
# "Newest" is read from the date in the name (bak-YYYYMMDD[-HHMM]-…), since a copy made with cp -a keeps old times.
set -e
KEEP=${KEEP:-3}
LEDGER_DAYS=${LEDGER_DAYS:-30}
NAME=claudepulse-prune
OLD=claude-usage-radar-prune  # the timer's name until 2026-10-23; removed by --install and --remove
UNITS=/etc/systemd/system

drop_old() {
    [ -f "$UNITS/$OLD.timer" ] || return 0
    systemctl disable --now "$OLD.timer" 2>/dev/null || true
    rm -f "$UNITS/$OLD.service" "$UNITS/$OLD.timer"
    echo "removed the old $OLD"
}

if [ "$1" = "--remove" ]; then
    drop_old
    systemctl disable --now "$NAME.timer" 2>/dev/null || true
    rm -f "$UNITS/$NAME.service" "$UNITS/$NAME.timer"
    systemctl daemon-reload
    echo "removed $NAME"
    exit 0
fi

DRY=""; INSTALL=""
case "$1" in
    -n) DRY=1; shift ;;
    --install) INSTALL=1; shift ;;
esac
[ -n "$1" ] || { echo "usage: sh prune-backups.sh [-n | --install] DIR"; exit 2; }
DIR=$(cd "$1" && pwd)
[ -f "$DIR/compose.yml" ] && [ -d "$DIR/app" ] || { echo "$DIR has no compose.yml and app/: not the server's folder"; exit 2; }

if [ -n "$INSTALL" ]; then
    [ "$(id -u)" = 0 ] || { echo "--install needs root"; exit 1; }
    drop_old
    SELF=$(cd "$(dirname "$0")" && pwd)/$(basename "$0")
    cat > "$UNITS/$NAME.service" <<EOF
[Unit]
Description=Remove old backups of the central report (ClaudePulse)

[Service]
Type=oneshot
ExecStart=/bin/sh $SELF $DIR
EOF
    cat > "$UNITS/$NAME.timer" <<EOF
[Unit]
Description=Daily: remove old backups of the central report

[Timer]
OnCalendar=daily
RandomizedDelaySec=1h
Persistent=true
Unit=$NAME.service

[Install]
WantedBy=timers.target
EOF
    systemctl daemon-reload
    systemctl enable --now "$NAME.timer"
    echo "registered $NAME.timer (daily) for $DIR; see: journalctl -u $NAME.service"
    exit 0
fi

# Names in, names out, newest first: the sort key is the date and the optional time after "bak-".
newest_first() {
    awk '{ s = $0; sub(/.*bak-/, "", s); d = substr(s, 1, 8); t = "0000"
           if (substr(s, 9, 1) == "-" && substr(s, 10, 4) ~ /^[0-9][0-9][0-9][0-9]$/) t = substr(s, 10, 4)
           print d t "\t" $0 }' | sort -r | cut -f2-
}

drop() {
    for p in "$@"; do
        [ -e "$p" ] || continue
        kb=$(du -sk "$p" | cut -f1)
        if [ -n "$DRY" ]; then echo "would remove $p (${kb} KB)"; else rm -rf -- "$p"; echo "removed $p (${kb} KB)"; fi
    done
}

# all but the newest $1 of the paths matching the glob $2
keep_newest() {
    n=$1; shift
    ls -d $1 2>/dev/null | newest_first | tail -n +$((n + 1)) | while IFS= read -r p; do drop "$p"; done
}

cd "$DIR"
keep_newest "$KEEP" 'app.bak-*'
keep_newest "$KEEP" 'compose.yml.bak-*'
keep_newest 1 'data/central-ledger.sqlite.bak-*'
find data -maxdepth 1 -name 'central-ledger.sqlite.bak-*' -mtime +"$LEDGER_DAYS" | while IFS= read -r p; do drop "$p"; done
for base in $(ls data 2>/dev/null | grep '\.bak-' | grep -v '^central-ledger\.sqlite\.' | sed 's/\.bak-.*//' | sort -u); do
    keep_newest "$KEEP" "data/$base.bak-*"
done
find data -maxdepth 1 -name 'viewer-cache.pickle.old*' -mtime +2 | while IFS= read -r p; do drop "$p"; done
echo "$(date '+%Y-%m-%d %H:%M') prune-backups ${DRY:+(dry run) }in $DIR done"
