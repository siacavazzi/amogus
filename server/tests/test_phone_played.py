"""Phones say whether they are new or returning; no ID is sent or logged."""
from server.tests.test_gameplay_event_log import EventLogTestCase

BACK = {'status': 'returning', 'new_visit': True, 'days_since_last': 6, 'hosting': 'first'}


class PhonePlayedTests(EventLogTestCase):
    def send(self, client, data):
        return client.emit('phone_played', data, callback=True)

    def test_a_player_reports_once_per_room(self):
        clients, room, ids, game = self.setup_started_game(3)
        self.assertEqual({'ok': True}, self.send(clients[0], BACK))
        self.assertEqual({'ok': True}, self.send(clients[0], BACK))
        rows = self.tracker.named('phone_played')
        self.assertEqual(1, len(rows))
        self.assertEqual(BACK, {key: rows[0][key] for key in BACK})

    def test_only_allowlisted_values_are_logged(self):
        clients, room, ids, game = self.setup_started_game(3)
        self.assertEqual({'ok': False}, self.send(clients[0], {'status': 'Sam'}))
        self.send(clients[1], {'status': 'new', 'days_since_last': 5, 'hosting': 'Sam', 'id': 'abc'})
        row = self.tracker.named('phone_played')[0]
        self.assertEqual(('new', None, 'unknown'), (row['status'], row['days_since_last'], row['hosting']))
        self.assertNotIn('id', row)

    def test_lobbies_practice_games_and_screens_are_not_counted(self):
        clients, room, ids, game = self.setup_lobby(3)
        self.assertEqual({'ok': False}, self.send(clients[0], BACK))
        game.game_running = game.test_mode = True
        self.assertEqual({'ok': False}, self.send(clients[0], BACK))
        self.assertEqual({'ok': False}, self.send(self.make_client(), BACK))
        self.assertEqual([], self.tracker.named('phone_played'))
