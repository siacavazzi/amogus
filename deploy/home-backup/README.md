# Nightly backup to a computer at home

The server writes `/opt/amogus/server/data/backup/` once a day after 08:00 UTC (see
`docs/gameplay-metrics.md`). A Mac at home copies it each night with its own SSH key, which
can only read that folder.

## One-time setup

On the Mac:

```bash
ssh-keygen -t ed25519 -N '' -C susparty-backup -f ~/.ssh/susparty_backup
mkdir -p ~/SusPartyBackups && cp pull.sh ~/SusPartyBackups/ && chmod +x ~/SusPartyBackups/pull.sh
cp com.susparty.backup.plist ~/Library/LaunchAgents/
launchctl load ~/Library/LaunchAgents/com.susparty.backup.plist
```

On the server, add one line to `/root/.ssh/authorized_keys` (the public key from
`~/.ssh/susparty_backup.pub`). `rrsync -ro` limits the key to read-only rsync inside the folder:

```
command="/usr/bin/rrsync -ro /opt/amogus/server/data/backup",restrict ssh-ed25519 AAAA... susparty-backup
```

Test with `~/SusPartyBackups/pull.sh`, then check `~/SusPartyBackups/backup.log`.

## What the Mac keeps

- `current/`: the latest copy (history.db, accounts.db, player_stats.db, stats.json, groups, links, task lists)
- `event-logs/`: every compressed raw event log, never deleted (the server drops them after ~13 months)
- `daily/YYYY-MM-DD/`: the databases from each of the last 60 days, and the 1st of every month forever

`accounts.db` holds host email addresses. Keep the folder on this computer only.
