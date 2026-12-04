"""All-time game history (2026-11-30): rounds and rooms kept forever, daily counts, archived logs, backup."""
import gzip
import json
import os
import sqlite3
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from server.assets import history_store
from server.assets.history_store import (ArchivingRotatingFileHandler, HistoryStore, archive_file,
                                         event_log_files, guess_country)
from server.assets.stats_tracker import StatsTracker

NOON = datetime(2026, 11, 30, 12, tzinfo=timezone.utc).timestamp()


def events_for_one_room(ts=NOON, rs='room-1', round_id='round-1'):
    return [
        {'event': 'room_created', 'timestamp': ts, 'room_session_id': rs, 'room_code': 'ABCD',
         'acquisition': {'source': 'google', 'landing_page': '/among-us-irl'}},
        {'event': 'host_entered', 'timestamp': ts + 1, 'room_session_id': rs, 'room_code': 'ABCD',
         'device_lang': 'nb-NO', 'game_lang': 'nb', 'utc_offset_minutes': 60, 'os_family': 'iOS',
         'participant_id': 'abc', 'connection_id': 'def'},
        {'event': 'player_joined', 'timestamp': ts + 2, 'room_session_id': rs, 'device_lang': 'sv',
         'game_lang': 'en', 'entry_method': 'qr', 'os_family': 'Android'},
        {'event': 'join_rejected', 'timestamp': ts + 3, 'reason': 'room_full'},
        {'event': 'round_ended', 'timestamp': ts + 600, 'room_session_id': rs, 'room_code': 'ABCD',
         'round_id': round_id, 'started_at': ts + 60, 'ended_at': ts + 600, 'outcome': 'completed',
         'end_state': 'victory', 'player_count_at_start': 7, 'intruder_count': 1, 'duration_seconds': 540,
         'task_list_code': 'SECRET', 'group': 'hash123', 'group_return': True, 'server_run_id': 'x',
         'acquisition': {'source': 'google', 'landing_page': '/among-us-irl'}},
        {'event': 'room_closed', 'timestamp': ts + 700, 'room_session_id': rs, 'room_code': 'ABCD',
         'reason': 'host_left', 'rounds_started': 1, 'player_count': 7, 'room_lifetime_seconds': 700},
    ]


class HistoryStoreTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.dir = Path(self.folder.name)
        self.store = HistoryStore(str(self.dir / 'history.db'), backup_dir=str(self.dir / 'backup'),
                                  logs_dir=str(self.dir / 'logs'))

    def tearDown(self):
        self.folder.cleanup()

    def rows(self, sql):
        return self.store.db.execute(sql).fetchall()

    def test_a_round_and_its_room_are_kept_without_codes_ids_or_names(self):
        for event in events_for_one_room():
            self.store.ingest(event)
        (country, players, raw), = self.rows('SELECT country, player_count, data FROM rounds')
        data = json.loads(raw)
        self.assertEqual(('NO', 7), (country, players))
        self.assertEqual('victory', data['end_state'])
        self.assertEqual('nb-NO', data['host_lang'])
        for secret in ('room_code', 'task_list_code', 'server_run_id', 'participant_id'):
            self.assertNotIn(secret, data)
        self.assertNotIn('ABCD', raw)
        self.assertNotIn('SECRET', raw)
        (source, room_country, rounds, room_raw), = self.rows('SELECT source, country, rounds_started, data FROM rooms')
        self.assertEqual(('google', 'NO', 1), (source, room_country, rounds))
        self.assertNotIn('ABCD', room_raw)

    def test_daily_counts_keep_events_reasons_languages_and_sources(self):
        for event in events_for_one_room():
            self.store.ingest(event)
        counts = {(m, v): c for m, v, c in self.rows('SELECT metric, value, count FROM daily_counts')}
        self.assertEqual(1, counts[('event', 'player_joined')])
        self.assertEqual(1, counts[('reason', 'join_rejected:room_full')])
        self.assertEqual(1, counts[('join_lang', 'sv')])
        self.assertEqual(1, counts[('join_country', 'SE')])
        self.assertEqual(1, counts[('join_entry', 'qr')])
        self.assertEqual(1, counts[('room_source', 'google')])

    def test_country_comes_only_from_the_language_tag(self):
        self.assertEqual('US', guess_country('en-US'))
        self.assertEqual('NO', guess_country('nb'))
        self.assertEqual('BR', guess_country('pt_BR'))
        self.assertIsNone(guess_country('en'))
        self.assertIsNone(guess_country(None))

    def test_group_hash_is_cleared_after_90_days_but_the_return_flag_stays(self):
        for event in events_for_one_room(ts=NOON - 100 * 86400):
            self.store.ingest(event)
        self.store.daily(now=NOON, force=True)
        data = json.loads(self.rows('SELECT data FROM rounds')[0][0])
        self.assertIsNone(data['group'])
        self.assertTrue(data['group_return'])

    def test_upkeep_runs_once_a_day_in_the_quiet_hours(self):
        early = datetime(2026, 12, 1, 3, tzinfo=timezone.utc).timestamp()
        self.assertFalse(self.store.daily(now=early))
        self.assertTrue(self.store.daily(now=early + 6 * 3600))
        self.assertFalse(self.store.daily(now=early + 7 * 3600))
        self.assertTrue((self.dir / 'backup' / 'history.db').exists())

    def test_backup_folder_holds_a_readable_copy_of_everything(self):
        (self.dir / 'lists').mkdir()
        (self.dir / 'lists' / 'ABC123.json').write_text('{}')
        accounts = sqlite3.connect(str(self.dir / 'accounts.db'))
        accounts.execute('CREATE TABLE accounts (id TEXT)')
        accounts.commit()
        archive = self.dir / 'logs' / 'archive'
        archive.mkdir(parents=True)
        (archive / 'gameplay-events-20261007-000000.jsonl.gz').write_bytes(gzip.compress(b'{}\n'))
        self.store.export_sources = [(str(self.dir / 'accounts.db'), 'accounts.db'),
                                     (str(self.dir / 'lists'), 'task_lists')]
        for event in events_for_one_room():
            self.store.ingest(event)
        self.store.export(str(self.dir / 'backup'))
        backup = self.dir / 'backup'
        copy = sqlite3.connect(str(backup / 'history.db'))
        self.assertEqual(1, copy.execute('SELECT COUNT(*) FROM rounds').fetchone()[0])
        self.assertTrue((backup / 'accounts.db').exists())
        self.assertTrue((backup / 'task_lists' / 'ABC123.json').exists())
        self.assertTrue((backup / 'event-logs' / 'gameplay-events-20261007-000000.jsonl.gz').exists())
        self.assertTrue((backup / 'README.txt').exists())

    def test_old_archives_are_removed_from_the_server_after_about_13_months(self):
        archive = self.dir / 'logs' / 'archive'
        archive.mkdir(parents=True)
        old, new = archive / 'old.jsonl.gz', archive / 'new.jsonl.gz'
        old.write_bytes(b'x')
        new.write_bytes(b'x')
        os.utime(old, (NOON - 500 * 86400, NOON - 500 * 86400))
        os.utime(new, (NOON - 10 * 86400, NOON - 10 * 86400))
        self.store.daily(now=NOON, force=True)
        self.assertFalse(old.exists())
        self.assertTrue(new.exists())


class LogArchiveTests(unittest.TestCase):
    def test_the_oldest_rotated_log_is_compressed_not_deleted(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, 'gameplay-events.jsonl')
            handler = ArchivingRotatingFileHandler(path, maxBytes=200, backupCount=2, encoding='utf-8')
            import logging
            logger = logging.Logger('t')
            logger.addHandler(handler)
            for n in range(40):
                logger.info(json.dumps({'event': 'x', 'timestamp': NOON + n, 'n': n}))
            handler.close()
            files = event_log_files(path, backup_count=2)
            archives = [f for f in files if f.endswith('.gz')]
            self.assertTrue(archives)
            numbers = []
            for name in files:
                opener = gzip.open if name.endswith('.gz') else open
                with opener(name, 'rt') as handle:
                    numbers += [json.loads(line)['n'] for line in handle]
            self.assertEqual(list(range(40)), numbers)

    def test_archive_is_named_by_its_first_event(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, 'gameplay-events.jsonl.9')
            Path(path).write_text(json.dumps({'timestamp': NOON}) + '\n')
            dest = archive_file(path)
            self.assertTrue(dest.endswith('gameplay-events-20261130-120000.jsonl.gz'))
            self.assertFalse(os.path.exists(path))


class StatsTrackerHistoryTests(unittest.TestCase):
    def test_a_new_history_fills_from_the_existing_log_and_old_stats_rows(self):
        with tempfile.TemporaryDirectory() as folder:
            logs = Path(folder) / 'logs'
            logs.mkdir()
            (logs / 'gameplay-events.jsonl.1').write_text(
                ''.join(json.dumps(e) + '\n' for e in events_for_one_room()))
            legacy = {'started_at': NOON - 60 * 86400, 'ended_at': NOON - 60 * 86400 + 500,
                      'room_code': 'WXYZ', 'player_count': 5, 'end_state': 'victory',
                      'fake_tasks_sent': [{'sender_name': 'Kid', 'task_text': 'secret'}]}
            (Path(folder) / 'stats.json').write_text(json.dumps({'completed_games': [legacy]}))
            tracker = StatsTracker(str(Path(folder) / 'stats.json'))
            db = tracker.history.db
            self.assertEqual(2, db.execute('SELECT COUNT(*) FROM rounds').fetchone()[0])
            raw = ' '.join(r[0] for r in db.execute('SELECT data FROM rounds'))
            self.assertNotIn('Kid', raw)
            self.assertNotIn('WXYZ', raw)

            # Live rounds land in the same file, and a restart doesn't fill it twice.
            game = SimpleNamespace(players=[1, 2, 3], acquisition={'source': 'direct', 'landing_page': '/'},
                                   room_code='ABCD', stats={}, created_at=time.time())
            tracker.record_game_started(game)
            tracker.record_game_ended(game)
            self.assertEqual(3, db.execute('SELECT COUNT(*) FROM rounds').fetchone()[0])
            again = StatsTracker(str(Path(folder) / 'stats.json'))
            self.assertEqual(3, again.history.db.execute('SELECT COUNT(*) FROM rounds').fetchone()[0])
            started = again.history.db.execute(
                "SELECT SUM(count) FROM daily_counts WHERE metric='event' AND value='server_started'").fetchone()[0]
            self.assertEqual(2, started)


if __name__ == '__main__':
    unittest.main()
