"""Shuffle-style intruder picks: anyone can be intruder, but a turn already had makes the next less likely."""
import random
import unittest
from collections import Counter

from server.assets import intruder_picks
from server.assets.player import Player
from server.tests.integration_helpers import SocketGameTestCase


def players(count):
    return [Player(sid=f's{i}', player_id=f'p{i}', username=f'P{i}', pic=0) for i in range(count)]


class PickRuleTests(unittest.TestCase):

    def test_a_new_room_picks_evenly(self):
        self.assertEqual([1.0] * 6, intruder_picks.weights({}, players(6)))

    def test_last_rounds_intruder_is_a_quarter_as_likely_but_still_possible(self):
        group = players(6)
        tally = {}
        intruder_picks.record_round(tally, group, [group[0]])
        odds = intruder_picks.weights(tally, group)
        self.assertEqual(0.25, odds[0])
        self.assertEqual([1.0] * 5, odds[1:])
        # 0.25 in 5.25: about 1 in 21, against 1 in 6 by pure chance
        self.assertAlmostEqual(0.048, odds[0] / sum(odds), places=3)

    def test_everyone_even_again_after_each_had_one_turn(self):
        group = players(4)
        tally = {}
        for player in group:
            intruder_picks.record_round(tally, group, [player])
        self.assertEqual([1.0] * 4, intruder_picks.weights(tally, group))

    def test_odds_never_reach_zero(self):
        group = players(3)
        tally = {}
        for _ in range(50):
            intruder_picks.record_round(tally, group, [group[0]])
        self.assertGreater(intruder_picks.weights(tally, group)[0], 0)
        self.assertEqual(4 ** -intruder_picks.MAX_LEAD, intruder_picks.weights(tally, group)[0])

    def test_a_newcomer_is_neither_owed_nor_ahead(self):
        group = players(5)
        tally = {}
        for round_number in range(4):
            intruder_picks.record_round(tally, group, [group[round_number]])
        newcomer = Player(sid='new', player_id='new', username='New', pic=0)
        odds = dict(zip([p.player_id for p in group + [newcomer]], intruder_picks.weights(tally, group + [newcomer])))
        # p4 sat out four rounds as crew: they are owed the most.
        self.assertEqual(1.0, odds['p4'])
        self.assertGreater(odds['new'], odds['p0'])
        self.assertLess(odds['new'], odds['p4'])

    def test_picks_the_requested_number_without_repeats(self):
        group = players(12)
        chosen = intruder_picks.pick(group, 3, {}, random.Random(1))
        self.assertEqual(3, len(set(chosen)))
        self.assertEqual(12, len(intruder_picks.pick(group, 20, {}, random.Random(1))))

    def test_back_to_back_repeats_are_rarer_than_by_pure_chance(self):
        rng = random.Random(7)
        repeats = 0
        never = 0
        games = 2000
        for _ in range(games):
            group = players(6)
            tally = {}
            last = None
            for _ in range(12):
                chosen = intruder_picks.pick(group, 1, tally, rng)
                intruder_picks.record_round(tally, group, chosen)
                repeats += chosen[0] is last
                last = chosen[0]
            never += any(tally[p.player_id]['times'] == 0 for p in group)
        repeat_rate = repeats / (games * 11)
        # Pure chance: 1 in 6 (17%) back to back, and in about 57% of games someone never gets a turn.
        self.assertLess(repeat_rate, 0.11)
        self.assertGreater(repeat_rate, 0.02)
        self.assertLess(never / games, 0.02)

    def test_late_joiner_counts_their_chance(self):
        tally = {}
        late = players(1)[0]
        intruder_picks.record_late_join(tally, late, 0.2, True)
        self.assertEqual({'times': 1, 'share': 0.2}, tally['p0'])


class PlayAgainTests(SocketGameTestCase):

    def play_again(self, clients, ids):
        clients[0].emit('reset', {'player_id': ids[0], 'force': True})
        self.drain_all(clients)

    def test_tally_survives_play_again_and_spreads_turns(self):
        random.seed(3)
        clients, room, ids, game = self.setup_started_game(4)
        dealt = [self.intruders(game)[0].player_id]
        for _ in range(7):
            self.play_again(clients, ids)
            self.start_game(clients[0], ids[0], clients)
            dealt.append(self.intruders(game)[0].player_id)
        counts = Counter(dealt)
        self.assertEqual(8, sum(t['times'] for t in game.intruder_tally.values()))
        self.assertEqual(dict(counts), {pid: t['times'] for pid, t in game.intruder_tally.items() if t['times']})
        self.assertAlmostEqual(2.0, game.intruder_tally[ids[0]]['share'])
        # 8 rounds of 4 players: everyone had at least one turn
        self.assertEqual(set(ids), set(counts))

    def test_a_reconnecting_phone_keeps_its_tally(self):
        clients, room, ids, game = self.setup_started_game(4)
        intruder = self.intruders(game)[0]
        phone = self.client_for_player(clients, ids, intruder)
        phone.disconnect()
        again = self.make_client()
        again.emit('join', {'room_code': room, 'username': intruder.username, 'player_id': intruder.player_id})
        self.drain(again)
        self.assertIs(intruder, game.getPlayerById(intruder.player_id))
        self.assertEqual(1, game.intruder_tally[intruder.player_id]['times'])
        self.assertEqual(0.25, intruder_picks.weights(game.intruder_tally, game.players)[game.players.index(intruder)])

    def test_round_start_counts_repeat_intruders(self):
        clients, room, ids, game = self.setup_started_game(4)
        self.assertEqual(0, game.repeat_intruder_count)
        first = self.intruders(game)[0].player_id
        self.play_again(clients, ids)
        self.start_game(clients[0], ids[0], clients)
        self.assertEqual(int(self.intruders(game)[0].player_id == first), game.repeat_intruder_count)


if __name__ == '__main__':
    unittest.main()
