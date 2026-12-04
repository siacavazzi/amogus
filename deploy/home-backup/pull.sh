#!/bin/bash
# Copies the Sus Party server's nightly backup folder to this computer. Run by launchd each night.
# Keeps: current/ (latest copy), event-logs/ (every compressed log ever, never deleted here),
# and a dated copy of the databases for each of the last 60 days plus the 1st of every month.
set -euo pipefail
DEST="${SUS_BACKUP_DIR:-$HOME/SusPartyBackups}"
KEY="${SUS_BACKUP_KEY:-$HOME/.ssh/susparty_backup}"
HOST="${SUS_BACKUP_HOST:-root@susparty.com}"
mkdir -p "$DEST/current" "$DEST/daily"
# The server's key only allows read-only rsync of /opt/amogus/server/data/backup, so the remote path is relative.
rsync -a --delete --exclude 'event-logs/' -e "ssh -i $KEY -o IdentitiesOnly=yes -o BatchMode=yes" \
  "$HOST:./" "$DEST/current/"
rsync -a -e "ssh -i $KEY -o IdentitiesOnly=yes -o BatchMode=yes" "$HOST:event-logs/" "$DEST/event-logs/"
DAY=$(date -u +%Y-%m-%d)
mkdir -p "$DEST/daily/$DAY"
cp "$DEST/current/"*.db "$DEST/current/"*.json "$DEST/daily/$DAY/" 2>/dev/null || true
# Drop dated copies older than 60 days, except the first of each month.
find "$DEST/daily" -mindepth 1 -maxdepth 1 -type d -mtime +60 ! -name '*-01' -exec rm -rf {} +
echo "$(date -u '+%Y-%m-%d %H:%M UTC') ok" >> "$DEST/backup.log"
