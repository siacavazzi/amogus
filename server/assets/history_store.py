"""All-time game history: one row per round and per room, kept forever, plus daily counts.

stats.json keeps only the last 1000 rounds and the gameplay event log is cut by size, so this
small SQLite file is the long-term record. It is filled from the same gameplay events the
event log gets (live, and once from the existing logs when the file is new), so the two agree.

What it never keeps: room codes, player names or ids, task, taunt or fake-task text, IP
addresses, link or task-list codes. Region is a country guessed from the host phone's
language tag, nothing finer. The one-way group hash is cleared 90 days after a round, which is
when the server forgets the group itself (assets/groups.py); the "returning group" fields stay.

It also writes the nightly backup folder (data/backup/) that a computer at home copies.
"""

import gzip
import json
import logging
import os
import shutil
import sqlite3
import time
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from threading import Lock

DAY = 86400
GROUP_HASH_DAYS = 90
ARCHIVE_KEEP_DAYS = 400            # compressed raw event logs kept on the server (the backup keeps all)
PENDING_ROOM_SECONDS = 2 * DAY      # host details for rooms that never send room_closed
UPKEEP_HOUR_UTC = 8                 # daily upkeep runs in the quiet hours (06:00-11:00 UTC)

# Never stored in history, whatever event they arrive on.
DROPPED_FIELDS = {
    'room_code', 'event_id', 'server_run_id', 'round_server_run_id', 'participant_id', 'connection_id',
    'task_list_code', 'schema_version', 'environment', 'event', 'timestamp',
    'fake_tasks_sent', 'fake_tasks_completed', 'taunts_sent', 'names', 'player_names', 'ip',
}

# Languages whose speakers are almost all in one country, for phones whose tag has no region.
_LANG_COUNTRY = {
    'nb': 'NO', 'nn': 'NO', 'no': 'NO', 'sv': 'SE', 'fi': 'FI', 'da': 'DK', 'is': 'IS', 'et': 'EE',
    'lv': 'LV', 'lt': 'LT', 'pl': 'PL', 'cs': 'CZ', 'sk': 'SK', 'hu': 'HU', 'ro': 'RO', 'bg': 'BG',
    'el': 'GR', 'uk': 'UA', 'ja': 'JP', 'ko': 'KR', 'th': 'TH', 'vi': 'VN', 'id': 'ID', 'ms': 'MY',
    'he': 'IL', 'tr': 'TR', 'hr': 'HR', 'sl': 'SI', 'sr': 'RS', 'ka': 'GE', 'hy': 'AM',
}


def guess_country(lang):
    """'en-US' -> 'US', 'nb' -> 'NO'; None when the tag doesn't say (plain 'en', 'es', ...)."""
    if not isinstance(lang, str) or not lang:
        return None
    parts = lang.replace('_', '-').split('-')
    for part in parts[1:]:
        if len(part) == 2 and part.isalpha():
            return part.upper()
    return _LANG_COUNTRY.get(parts[0].lower())


def _primary_lang(lang):
    return lang.replace('_', '-').split('-')[0].lower()[:8] if isinstance(lang, str) and lang else None


def _day(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime('%Y-%m-%d')


def _clean(value, depth=0):
    """Plain values only; drops anything that isn't a number, short string, or small list/dict of those."""
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return value[:80]
    if depth < 2 and isinstance(value, dict):
        return {str(k)[:40]: _clean(v, depth + 1) for k, v in list(value.items())[:40] if k not in DROPPED_FIELDS}
    if depth < 2 and isinstance(value, list):
        return [_clean(v, depth + 1) for v in value[:20]]
    return None


def history_fields(record):
    return {key: _clean(value) for key, value in record.items() if key not in DROPPED_FIELDS}


class HistoryStore:
    def __init__(self, path, backup_dir=None, logs_dir=None, export_sources=()):
        self.path = path
        self.backup_dir = backup_dir
        self.logs_dir = logs_dir
        self.export_sources = list(export_sources)   # (path, name) of extra files/folders to back up
        self.lock = Lock()
        os.makedirs(os.path.dirname(path) or '.', exist_ok=True)
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.executescript('''
            CREATE TABLE IF NOT EXISTS rounds (
                round_id TEXT PRIMARY KEY, day TEXT, started_at REAL, ended_at REAL, outcome TEXT,
                end_state TEXT, player_count INTEGER, intruder_count INTEGER, duration_seconds REAL,
                country TEXT, room_session_id TEXT, data TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS rounds_day ON rounds(day);
            CREATE TABLE IF NOT EXISTS rooms (
                room_session_id TEXT PRIMARY KEY, day TEXT, created_at REAL, closed_at REAL,
                rounds_started INTEGER, player_count INTEGER, source TEXT, country TEXT, data TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS rooms_day ON rooms(day);
            CREATE TABLE IF NOT EXISTS daily_counts (
                day TEXT, metric TEXT, value TEXT, count INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (day, metric, value));
            CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
        ''')
        self.db.commit()
        self.pending = {}            # room_session_id -> host details until the room closes
        self.last_export_day = self._meta('last_export_day')

    # ---- small helpers ----

    def _meta(self, key):
        row = self.db.execute('SELECT value FROM meta WHERE key = ?', (key,)).fetchone()
        return row[0] if row else None

    def _set_meta(self, key, value):
        self.db.execute('INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)', (key, value))

    def _count(self, day, metric, value, n=1):
        if value is None:
            return
        self.db.execute('INSERT INTO daily_counts (day, metric, value, count) VALUES (?, ?, ?, ?) '
                        'ON CONFLICT(day, metric, value) DO UPDATE SET count = count + excluded.count',
                        (day, metric, str(value)[:60], n))

    def _room(self, rs):
        room = self.pending.get(rs)
        if room is None:
            room = self.pending[rs] = {'seen': time.time()}
        return room

    # ---- filling ----

    def ingest(self, record, commit=True):
        """Take one gameplay event (the dict written to gameplay-events.jsonl)."""
        try:
            with self.lock:
                self._ingest_locked(record)
                if commit:
                    self.db.commit()
        except Exception:
            logging.getLogger('app_logger').exception('History write failed')

    def _ingest_locked(self, r):
        event, ts = r.get('event'), r.get('timestamp')
        if not isinstance(event, str) or not isinstance(ts, (int, float)):
            return
        day = _day(ts)
        self._count(day, 'event', event)
        if r.get('reason') and (event.endswith('_rejected') or event in ('reconnect_failed', 'socket_error', 'room_closed')):
            self._count(day, 'reason', f'{event}:{r["reason"]}')
        rs = r.get('room_session_id')

        if event == 'player_joined':
            self._count(day, 'join_lang', _primary_lang(r.get('device_lang')))
            self._count(day, 'join_game_lang', _primary_lang(r.get('game_lang')))
            self._count(day, 'join_country', guess_country(r.get('device_lang')))
            self._count(day, 'join_entry', r.get('entry_method'))
            self._count(day, 'join_os', r.get('os_family'))
        elif event == 'room_created':
            acquisition = r.get('acquisition') or {}
            self._count(day, 'room_source', acquisition.get('source'))
            self._count(day, 'room_page', acquisition.get('landing_page'))
            if rs:
                self._room(rs).update(created_at=ts, acquisition=_clean(acquisition))
        elif event == 'host_entered' and rs:
            room = self._room(rs)
            for key in ('device_lang', 'game_lang', 'utc_offset_minutes', 'os_family', 'browser_family',
                        'device_type', 'setup_origin', 'group_via'):
                if r.get(key) is not None:
                    room['host_' + key if not key.startswith(('setup', 'group')) else key] = _clean(r.get(key))
        elif event in ('round_ended', 'round_interrupted'):
            self._save_round(r, rs)
        elif event == 'room_closed' and rs:
            self._save_room(r, rs, ts, day)

        if len(self.pending) > 500:
            cutoff = time.time() - PENDING_ROOM_SECONDS
            for key in [k for k, v in self.pending.items() if v.get('seen', 0) < cutoff]:
                del self.pending[key]

    def _host(self, rs):
        room = self.pending.get(rs) or {}
        lang = room.get('host_device_lang')
        return room, {
            'host_lang': lang, 'host_game_lang': room.get('host_game_lang'),
            'host_utc_offset_minutes': room.get('host_utc_offset_minutes'),
            'host_os': room.get('host_os_family'), 'host_browser': room.get('host_browser_family'),
            'country': guess_country(lang),
        }

    def _save_round(self, r, rs):
        round_id = r.get('round_id')
        if not round_id:
            return
        _, host = self._host(rs)
        data = {**history_fields(r), **{k: v for k, v in host.items() if v is not None}}
        if not data.get('country'):
            existing = self.db.execute('SELECT country FROM rounds WHERE round_id = ?', (round_id,)).fetchone()
            data['country'] = existing[0] if existing else None
        started = r.get('started_at')
        self._put_round(round_id, data, started if isinstance(started, (int, float)) else r['timestamp'])

    def _put_round(self, round_id, data, started):
        self.db.execute(
            'INSERT OR REPLACE INTO rounds (round_id, day, started_at, ended_at, outcome, end_state, player_count,'
            ' intruder_count, duration_seconds, country, room_session_id, data) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',
            (round_id, _day(started), started, data.get('ended_at'), data.get('outcome'), data.get('end_state'),
             data.get('player_count_at_start') or data.get('player_count'), data.get('intruder_count'),
             data.get('duration_seconds'), data.get('country'), data.get('room_session_id'),
             json.dumps(data, separators=(',', ':'))))

    def _save_room(self, r, rs, ts, day):
        room, host = self._host(rs)
        acquisition = room.get('acquisition') or {}
        data = {**history_fields(r), **{k: v for k, v in host.items() if v is not None},
                'acquisition': acquisition, 'setup_origin': r.get('setup_origin') or room.get('setup_origin'),
                'group_via': room.get('group_via')}
        created = room.get('created_at') or (ts - r['room_lifetime_seconds']
                                             if isinstance(r.get('room_lifetime_seconds'), (int, float)) else ts)
        self.db.execute(
            'INSERT OR REPLACE INTO rooms (room_session_id, day, created_at, closed_at, rounds_started, player_count,'
            ' source, country, data) VALUES (?,?,?,?,?,?,?,?,?)',
            (rs, _day(created), created, ts, r.get('rounds_started'), r.get('player_count'),
             acquisition.get('source'), host['country'], json.dumps(data, separators=(',', ':'))))
        self.pending.pop(rs, None)

    def add_legacy_round(self, row):
        """A round from stats.json that the event logs don't have (before Oct 7, 2026). Never overwrites."""
        started = row.get('started_at')
        if not isinstance(started, (int, float)):
            return
        round_id = row.get('round_id') or f'legacy-{started:.3f}'
        if self.db.execute('SELECT 1 FROM rounds WHERE round_id = ?', (round_id,)).fetchone():
            return
        data = history_fields(row)
        data.setdefault('outcome', 'completed')
        data['source_of_record'] = 'stats.json'
        self._put_round(round_id, data, started)

    # ---- one-time fill from what the server already has ----

    def backfill(self, event_files, legacy_rounds=()):
        """Fill a new history file from the existing event logs (oldest first) and stats.json rows."""
        if self._meta('backfilled_at'):
            return False
        started = time.monotonic()
        lines = 0
        with self.lock:
            for path in event_files:
                opener = gzip.open if path.endswith('.gz') else open
                try:
                    with opener(path, 'rt', encoding='utf-8', errors='replace') as handle:
                        for line in handle:
                            try:
                                record = json.loads(line)
                            except ValueError:
                                continue
                            if isinstance(record, dict):
                                self._ingest_locked(record)
                                lines += 1
                except OSError:
                    continue
            for row in legacy_rounds:
                if isinstance(row, dict):
                    self.add_legacy_round(row)
            self._set_meta('backfilled_at', str(time.time()))
            self.db.commit()
        logging.getLogger('app_logger').info(
            f'History backfilled from {lines} events in {time.monotonic() - started:.1f}s')
        return True

    # ---- daily upkeep: privacy clean-up, log archive pruning, backup folder ----

    def daily(self, now=None, force=False):
        now = now or time.time()
        today = _day(now)
        if not force and (self.last_export_day == today
                          or datetime.fromtimestamp(now, timezone.utc).hour < UPKEEP_HOUR_UTC):
            return False
        self.last_export_day = today
        try:
            with self.lock:
                self._clear_old_group_hashes(now)
                self._set_meta('last_export_day', today)
                self.db.commit()
            self._prune_archives(now)
            if self.backup_dir:
                self.export(self.backup_dir)
        except Exception:
            logging.getLogger('app_logger').exception('History daily upkeep failed')
        return True

    def _clear_old_group_hashes(self, now):
        cutoff = now - GROUP_HASH_DAYS * DAY
        rows = self.db.execute("SELECT round_id, data FROM rounds WHERE started_at < ? AND data LIKE '%\"group\":\"%'",
                               (cutoff,)).fetchall()
        for round_id, raw in rows:
            data = json.loads(raw)
            if data.get('group'):
                data['group'] = None
                self.db.execute('UPDATE rounds SET data = ? WHERE round_id = ?',
                                (json.dumps(data, separators=(',', ':')), round_id))

    def _archive_dir(self):
        return os.path.join(self.logs_dir, 'archive') if self.logs_dir else None

    def _prune_archives(self, now):
        folder = self._archive_dir()
        if not folder or not os.path.isdir(folder):
            return
        for name in os.listdir(folder):
            path = os.path.join(folder, name)
            if name.endswith('.gz') and now - os.path.getmtime(path) > ARCHIVE_KEEP_DAYS * DAY:
                os.remove(path)

    def export(self, folder):
        """Write a consistent copy of everything worth keeping into one folder for the home backup."""
        os.makedirs(folder, exist_ok=True)
        tmp = os.path.join(folder, 'history.db.tmp')
        with self.lock:
            target = sqlite3.connect(tmp)
            self.db.backup(target)
            target.close()
        os.replace(tmp, os.path.join(folder, 'history.db'))
        for source, name in self.export_sources:
            if not os.path.exists(source):
                continue
            dest = os.path.join(folder, name)
            if source.endswith('.db'):
                src, tmp = sqlite3.connect(source), dest + '.tmp'
                out = sqlite3.connect(tmp)
                src.backup(out)
                out.close()
                src.close()
                os.replace(tmp, dest)
            elif os.path.isdir(source):
                _sync_folder(source, dest)
            else:
                shutil.copy2(source, dest + '.tmp')
                os.replace(dest + '.tmp', dest)
        archive = self._archive_dir()
        if archive and os.path.isdir(archive):
            out = os.path.join(folder, 'event-logs')
            os.makedirs(out, exist_ok=True)
            for name in os.listdir(archive):
                if name.endswith('.gz') and not os.path.exists(os.path.join(out, name)):
                    shutil.copy2(os.path.join(archive, name), os.path.join(out, name))
        with open(os.path.join(folder, 'README.txt'), 'w') as handle:
            handle.write(BACKUP_README.format(when=datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')))



def _sync_folder(source, dest):
    """Copy files that are new or changed since the last night (task lists are many small files)."""
    for root, _, files in os.walk(source):
        out = os.path.join(dest, os.path.relpath(root, source))
        os.makedirs(out, exist_ok=True)
        for name in files:
            src, dst = os.path.join(root, name), os.path.join(out, name)
            stat = os.stat(src)
            try:
                same = os.stat(dst)
                if same.st_size == stat.st_size and int(same.st_mtime) == int(stat.st_mtime):
                    continue
            except OSError:
                pass
            shutil.copy2(src, dst)


BACKUP_README = """Sus Party nightly backup, written {when}.

history.db         all-time history: tables rounds, rooms, daily_counts (open with sqlite3)
accounts.db        host accounts (emails) - private
player_stats.db    signed-in players' round stats - private
stats.json         dashboard counters and the last 1000 rounds
groups.json, game_links.json, task_lists/   saved groups, saved game links, saved task lists
event-logs/        compressed raw gameplay events (one file per ~10 MB of log)

The server rewrites this folder every night. Keep your own copies; old event logs are
removed from the server after about 13 months but never from this folder's copies.
"""


class ArchivingRotatingFileHandler(RotatingFileHandler):
    """Rotates like RotatingFileHandler, but the oldest file is compressed into logs/archive/
    instead of being deleted. Recent files stay plain so the dashboard reads them as before."""

    def doRollover(self):
        oldest = f'{self.baseFilename}.{self.backupCount}'
        if self.backupCount > 0 and os.path.exists(oldest):
            try:
                archive_file(oldest)
            except OSError:
                logging.getLogger('app_logger').exception('Event log archive failed')
        super().doRollover()


def archive_file(path):
    """Gzip a rotated log into archive/, named by its first event's UTC time, then remove it."""
    folder = os.path.join(os.path.dirname(path), 'archive')
    os.makedirs(folder, exist_ok=True)
    first = None
    with open(path, 'r', encoding='utf-8', errors='replace') as handle:
        try:
            first = json.loads(handle.readline()).get('timestamp')
        except (ValueError, AttributeError):
            pass
    stamp = datetime.fromtimestamp(first if isinstance(first, (int, float)) else os.path.getmtime(path),
                                   timezone.utc).strftime('%Y%m%d-%H%M%S')
    base = os.path.basename(path).split('.jsonl')[0]
    dest = os.path.join(folder, f'{base}-{stamp}.jsonl.gz')
    with open(path, 'rb') as src, gzip.open(dest + '.tmp', 'wb', compresslevel=6) as out:
        shutil.copyfileobj(src, out)
    os.replace(dest + '.tmp', dest)
    os.remove(path)
    return dest


def event_log_files(events_path, backup_count=9):
    """Every gameplay event file, oldest first: archives, then .N ... .1, then the live file."""
    folder = os.path.join(os.path.dirname(events_path), 'archive')
    archives = sorted(os.path.join(folder, n) for n in os.listdir(folder) if n.endswith('.gz')) \
        if os.path.isdir(folder) else []
    rotated = [f'{events_path}.{n}' for n in range(backup_count, 0, -1)]
    return archives + [p for p in rotated + [events_path] if os.path.exists(p)]
