from unittest.mock import patch

from server.tests.integration_helpers import SocketGameTestCase

CONFIG = {'num_intruders': 2, 'starting_cards': 0, 'card_draw_probability': 0, 'task_ratio': 1}


class TasksDoneVoteTests(SocketGameTestCase):
    """Once every task is done the intruders are known; voting out any one of them wins for the crew."""

    def start(self, player_count=7, config=None):
        return self.setup_started_game(player_count, config={**CONFIG, **(config or {})})

    def finish_tasks(self, clients, ids, game):
        while game.crew_score < game.taskGoal and not game.intruders_revealed:
            player = next(p for p in self.crew(game) if p.alive)
            self.client_for_player(clients, ids, player).emit('complete_task', {'player_id': player.player_id})

    def open_voting(self, clients, ids, game):
        with patch('assets.meeting.Thread'):
            for player in self.living(game):
                self.client_for_player(clients, ids, player).emit('ready', {'player_id': player.player_id})
        self.assertEqual('voting', game.meeting.stage)
        self.drain_all(clients)

    def everyone_votes_for(self, clients, ids, game, target):
        for player in self.living(game):
            self.client_for_player(clients, ids, player).emit(
                'vote', {'player_id': player.player_id, 'votedFor': target.player_id})

    def test_voting_out_one_of_two_revealed_intruders_wins_for_crew(self):
        clients, _, ids, game = self.start()
        self.finish_tasks(clients, ids, game)
        self.assertTrue(game.intruders_revealed)
        self.assertEqual('tasks_complete', game.meeting.trigger)
        self.open_voting(clients, ids, game)

        first, second = self.intruders(game)
        self.everyone_votes_for(clients, ids, game, first)

        self.assertFalse(first.alive)
        self.assertTrue(second.alive)
        self.assertEqual('victory', game.end_state)
        self.assertEqual('intruders_voted_out', game.stats['win_condition'])
        for events in self.drain_all(clients).values():
            end = self.first_event(events, 'end_game')
            self.assertIsNotNone(end)
            self.assertEqual('victory', end['result'])

    def test_a_later_meeting_after_the_reveal_also_wins_when_an_intruder_goes(self):
        clients, _, ids, game = self.start()
        self.finish_tasks(clients, ids, game)
        self.open_voting(clients, ids, game)
        game.meeting.end_meeting()  # The tasks-done vote ran out with nobody voted out.
        self.assertIsNone(game.end_state)
        self.drain_all(clients)

        caller = next(p for p in self.crew(game) if p.alive)
        self.client_for_player(clients, ids, caller).emit('meeting', {'player_id': caller.player_id})
        self.open_voting(clients, ids, game)
        self.everyone_votes_for(clients, ids, game, self.intruders(game)[1])

        self.assertEqual('victory', game.end_state)

    def test_before_the_reveal_one_of_two_intruders_voted_out_keeps_the_round_going(self):
        clients, _, ids, game = self.start()
        caller = self.crew(game)[0]
        self.client_for_player(clients, ids, caller).emit('meeting', {'player_id': caller.player_id})
        self.open_voting(clients, ids, game)

        self.everyone_votes_for(clients, ids, game, self.intruders(game)[0])

        self.assertIsNone(game.end_state)
        self.assertFalse(game.intruders_revealed)
