"""A crewmate's hand of three tasks, timed Priority tasks, swaps, and the cards that use them."""
from unittest.mock import patch

from server.tests.integration_helpers import SocketGameTestCase
from assets import task_hand


class TaskHandTests(SocketGameTestCase):
    QUIET = {'starting_cards': 0, 'card_draw_probability': 0}

    def start(self, players=5, **kwargs):
        clients, room, ids, game = self.setup_started_game(players, config={**self.QUIET, **kwargs})
        return clients, room, ids, game

    def emit_as(self, clients, ids, player, event, data=None):
        client = self.client_for_player(clients, ids, player)
        client.emit(event, {'player_id': player.player_id, 'round_id': None, **(data or {})})
        return self.drain(client)

    def complete(self, clients, ids, game, player, assignment_id):
        client = self.client_for_player(clients, ids, player)
        client.emit('complete_task', {'player_id': player.player_id, 'assignment_id': assignment_id})
        return self.drain(client)

    def test_every_crewmate_gets_a_hand_of_three_and_intruders_none(self):
        clients, room, ids, game = self.start()
        for player in self.crew(game):
            self.assertEqual(task_hand.HAND_SIZE, len(player.hand))
            self.assertEqual(len(player.hand), len({task['assignment_id'] for task in player.hand}))
            self.assertIsNone(player.priority)
        for player in self.intruders(game):
            self.assertEqual([], player.hand)

    def test_any_task_in_the_hand_can_be_done_and_its_slot_refills(self):
        clients, room, ids, game = self.start()
        crew = self.crew(game)[0]
        last = crew.hand[2]
        kept = [task['assignment_id'] for task in crew.hand[:2]]
        events = self.complete(clients, ids, game, crew, last['assignment_id'])
        self.assertEqual(1, game.crew_score)
        self.assertEqual(1, crew.round_tasks_done)
        self.assertEqual(kept, [task['assignment_id'] for task in crew.hand[:2]])
        self.assertNotEqual(last['assignment_id'], crew.hand[2]['assignment_id'])
        shown = self.first_event(events, 'task')
        self.assertEqual(3, len(shown['hand']))
        self.assertEqual(1, shown['tasks_done'])

    def test_a_swap_needs_a_finished_priority_task(self):
        clients, room, ids, game = self.start()
        crew = self.crew(game)[0]
        first = crew.hand[0]['assignment_id']
        client = self.client_for_player(clients, ids, crew)
        refused = client.emit('swap_task', {'player_id': crew.player_id, 'round_id': game.round_id,
                                             'assignment_id': first}, callback=True)
        self.assertEqual('no_swaps', refused.get('reason'))
        self.assertEqual(first, crew.hand[0]['assignment_id'])

        task_hand.give_priority(game, crew, {'task': 'Priority job', 'location': 'Kitchen'})
        self.complete(clients, ids, game, crew, crew.priority['assignment_id'])
        self.assertEqual(1, crew.swaps)
        self.assertEqual(1, game.crew_score)
        self.assertIsNone(crew.priority)
        self.assertIsNotNone(crew.next_priority_in)

        ok = client.emit('swap_task', {'player_id': crew.player_id, 'round_id': game.round_id,
                                        'assignment_id': first}, callback=True)
        self.assertTrue(ok.get('ok'))
        self.assertEqual(0, crew.swaps)
        self.assertNotEqual(first, crew.hand[0]['assignment_id'])

    def test_round_summary_counts_priority_tasks_and_swaps_but_not_fakes(self):
        clients, room, ids, game = self.start()
        first, second = self.crew(game)[:2]
        task_hand.give_priority(game, first, {'task': 'Priority job', 'location': 'Kitchen'})
        self.complete(clients, ids, game, first, first.priority['assignment_id'])
        task_hand.give_priority(game, second, {'task': 'Another job', 'location': 'Hall'})
        second.priority['time_left'] = 1
        with game.state_lock:
            task_hand.priority_tick(game)
        task_hand.give_priority(game, second, {'task': 'Fake job', 'location': 'Hall'}, fake=True)
        self.complete(clients, ids, game, second, second.priority['assignment_id'])
        client = self.client_for_player(clients, ids, first)
        client.emit('swap_task', {'player_id': first.player_id, 'round_id': game.round_id,
                                  'assignment_id': first.hand[0]['assignment_id']}, callback=True)
        summary = game.task_summary()
        self.assertEqual(2, summary['priority_given'])
        self.assertEqual(1, summary['priority_done'])
        self.assertEqual(1, summary['priority_missed'])
        self.assertEqual(1, summary['swaps_used'])
        self.assertEqual(task_hand.PRIORITY_SECONDS, summary['priority_seconds_at_end'])

    def test_priority_clock_deals_one_then_expires_it_and_pauses_in_meetings(self):
        clients, room, ids, game = self.start()
        crew = self.crew(game)[0]
        crew.next_priority_in = 1
        with game.state_lock:
            changed = task_hand.priority_tick(game)
        self.assertIn(crew, changed)
        self.assertEqual(task_hand.PRIORITY_SECONDS, crew.priority['time_left'])

        game.meeting = True  # any meeting stops the clock
        with game.state_lock:
            task_hand.priority_tick(game)
        self.assertEqual(task_hand.PRIORITY_SECONDS, crew.priority['time_left'])
        game.meeting = None
        with game.state_lock:
            resumed = task_hand.priority_tick(game)
        self.assertIn(crew, resumed)  # phones get the true time left after a meeting

        crew.priority['time_left'] = 1
        with game.state_lock:
            task_hand.priority_tick(game)
        self.assertIsNone(crew.priority)
        self.assertGreaterEqual(crew.next_priority_in, task_hand.NEXT_PRIORITY_SECONDS[0])

    def test_priority_timer_shortens_while_the_room_beats_three_in_four_and_eases_back(self):
        clients, room, ids, game = self.start()
        task_hand.reset_priority_timing(game)
        for _ in range(3):
            task_hand.record_priority_result(game, True)
        self.assertEqual(60, task_hand.priority_seconds(game))  # too few to judge yet
        task_hand.record_priority_result(game, True)
        self.assertEqual(55, task_hand.priority_seconds(game))
        for _ in range(2):
            task_hand.record_priority_result(game, True)
        self.assertEqual(55, task_hand.priority_seconds(game))  # one step at most every 3 results
        task_hand.record_priority_result(game, True)
        self.assertEqual(50, task_hand.priority_seconds(game))
        for _ in range(30):
            task_hand.record_priority_result(game, True)
        self.assertEqual(task_hand.PRIORITY_MIN_SECONDS, task_hand.priority_seconds(game))

        for _ in range(6):
            task_hand.record_priority_result(game, False)
        self.assertEqual(40, task_hand.priority_seconds(game))
        crew = self.crew(game)[0]
        task_hand.give_priority(game, crew, {'task': 'Quick job', 'location': 'Kitchen'})
        self.assertEqual(40, crew.priority['time_left'])
        self.assertEqual(40, task_hand.hand_state(game, crew)['priority']['seconds'])

    def test_finished_and_expired_priorities_feed_the_timer_but_fakes_do_not(self):
        clients, room, ids, game = self.start()
        crew = self.crew(game)[0]
        task_hand.give_priority(game, crew, {'task': 'Priority job', 'location': 'Kitchen'})
        self.complete(clients, ids, game, crew, crew.priority['assignment_id'])
        self.assertEqual([True], game.priority_results)
        task_hand.give_priority(game, crew, {'task': 'Fake job', 'location': 'Kitchen'}, fake=True)
        task_hand.end_priority(crew, game, finished=False)
        self.assertEqual([True], game.priority_results)
        task_hand.give_priority(game, crew, {'task': 'Slow job', 'location': 'Kitchen'})
        crew.priority['time_left'] = 1
        with game.state_lock:
            task_hand.priority_tick(game)
        self.assertEqual([True, False], game.priority_results)

    def test_area_denial_locks_tasks_already_in_hand(self):
        clients, room, ids, game = self.start()
        crew = self.crew(game)[0]
        blocked = crew.hand[0]
        game.denied_location = blocked['location']
        events = self.complete(clients, ids, game, crew, blocked['assignment_id'])
        self.assertEqual(0, game.crew_score)
        self.assertEqual(blocked['assignment_id'], crew.hand[0]['assignment_id'])

    def test_area_denial_tells_every_phone_when_it_starts_and_when_it_ends(self):
        # Phones used to learn about the lock only when they next asked for the room (a task tap),
        # and kept showing it after it ran out (Sam on beta 2026.11.30.88).
        import time as real_time
        clients, room, ids, game = self.start()
        intruder = self.intruders(game)[0]
        crew = self.crew(game)[0]
        crew_client = self.client_for_player(clients, ids, crew)
        self.drain(crew_client)
        card = self.inject_card(game, intruder, 'Area Denial', location='Kitchen', duration=1, countdown=True)
        self.emit_as(clients, ids, intruder, 'play_card', {'card_id': card.id})
        self.assertEqual('Kitchen', game.denied_location)
        self.assertEqual('Kitchen', self.first_event(self.drain(crew_client), 'active_denial'))
        for _ in range(40):
            if game.denied_location is None:
                break
            real_time.sleep(0.1)
        self.assertIsNone(game.denied_location)
        self.assertEqual('none', self.first_event(self.drain(crew_client), 'active_denial'))

    def test_an_intruder_can_put_stolen_tasks_away(self):
        clients, room, ids, game = self.start()
        intruder = self.intruders(game)[0]
        intruder.stolen = {'from': 'Alex', 'tasks': [{'task': 'One', 'location': 'Hall'}]}
        client = self.client_for_player(clients, ids, intruder)
        result = client.emit('clear_stolen', {'player_id': intruder.player_id}, callback=True)
        self.assertTrue(result.get('ok'))
        self.assertIsNone(intruder.stolen)
        shown = self.first_event(self.drain(client), 'task')
        self.assertIsNone(shown['stolen'])

    def test_fake_task_goes_to_the_crewmate_most_due_a_priority(self):
        clients, room, ids, game = self.start()
        intruder = self.intruders(game)[0]
        crew = self.crew(game)
        for player in crew:
            player.priority_idle = 5
        crew[1].priority_idle = 90
        card = self.inject_card(game, intruder, 'Fake Task', requires_input=True)
        self.emit_as(clients, ids, intruder, 'play_card', {
            'card_id': card.id, 'extra_data': {'task_text': 'Count the spoons', 'task_location': 'Kitchen'}})
        self.assertNotIn(card, intruder.cards)
        self.assertTrue(crew[1].priority['is_fake'])
        self.assertEqual('Count the spoons', crew[1].priority['task'])
        self.assertEqual(crew[1].username, game.stats['fake_tasks_sent'][0]['target_name'])
        self.assertTrue(all(player.priority is None for player in crew if player is not crew[1]))

    def test_steal_tasks_shows_the_hand_to_the_intruder_and_redeals_the_victim(self):
        clients, room, ids, game = self.start()
        intruder, victim = self.intruders(game)[0], self.crew(game)[0]
        before = [(task['task'], task['location']) for task in victim.hand]
        before_ids = [task['assignment_id'] for task in victim.hand]
        card = self.inject_card(game, intruder, 'Steal Tasks', requires_input=True)
        self.emit_as(clients, ids, intruder, 'play_card', {
            'card_id': card.id, 'extra_data': {'target_player_id': victim.player_id}})
        self.assertEqual(victim.username, intruder.stolen['from'])
        self.assertEqual(before, [(task['task'], task['location']) for task in intruder.stolen['tasks']])
        self.assertTrue(set(before_ids).isdisjoint(task['assignment_id'] for task in victim.hand))
        self.assertEqual(task_hand.HAND_SIZE, len(victim.hand))
        events = self.drain(self.client_for_player(clients, ids, victim))
        self.assertTrue(any(event['name'] == 'tasks_stolen' for event in events))

        caller = self.crew(game)[1]
        game.start_meeting(caller)
        self.assertIsNone(intruder.stolen)

    def test_reshuffle_redeals_every_crew_hand(self):
        clients, room, ids, game = self.start()
        intruder = self.intruders(game)[0]
        before = {player.player_id: {task['assignment_id'] for task in player.hand} for player in self.crew(game)}
        card = self.inject_card(game, intruder, 'Reshuffle')
        self.emit_as(clients, ids, intruder, 'play_card', {'card_id': card.id})
        for player in self.crew(game):
            self.assertTrue(before[player.player_id].isdisjoint(task['assignment_id'] for task in player.hand))

    def test_rally_gives_every_crewmate_a_real_priority_in_one_area_after_the_first_minute(self):
        clients, room, ids, game = self.start()
        intruder = self.intruders(game)[0]
        card = self.inject_card(game, intruder, 'Rally', requires_input=True)
        play = {'card_id': card.id, 'extra_data': {'location': 'Yard'}}
        with patch.object(game, 'play_seconds', return_value=20):
            self.emit_as(clients, ids, intruder, 'play_card', play)
        self.assertIn(card, intruder.cards)
        with patch.object(game, 'play_seconds', return_value=90):
            self.emit_as(clients, ids, intruder, 'play_card', play)
        self.assertNotIn(card, intruder.cards)
        for player in self.crew(game):
            self.assertEqual('Yard', player.priority['location'])
            self.assertFalse(player.priority.get('is_fake'))

    def test_rally_times_the_first_minute_even_when_the_round_is_not_counted_in_stats(self):
        # Test-mode and 2-player rounds have no stats clock (round_seconds is None). Rally used to
        # read that clock as 0 seconds and refused forever.
        clients, room, ids, game = self.start()
        game.round_started_monotonic = None
        self.assertIsNone(game.round_seconds())
        intruder = self.intruders(game)[0]
        card = self.inject_card(game, intruder, 'Rally', requires_input=True)
        play = {'card_id': card.id, 'extra_data': {'location': 'Yard'}}
        self.emit_as(clients, ids, intruder, 'play_card', play)
        self.assertIn(card, intruder.cards)
        game.play_started_monotonic -= 90
        self.emit_as(clients, ids, intruder, 'play_card', play)
        self.assertNotIn(card, intruder.cards)

    def test_rally_waits_behind_a_priority_task_the_crewmate_already_has(self):
        clients, room, ids, game = self.start()
        intruder = self.intruders(game)[0]
        busy, late, free = self.crew(game)[:3]
        task_hand.give_priority(game, busy, {'task': 'Own job', 'location': 'Kitchen'})
        task_hand.give_priority(game, late, {'task': 'Slow job', 'location': 'Hall'})
        own = busy.priority['assignment_id']
        card = self.inject_card(game, intruder, 'Rally', requires_input=True)
        with patch.object(game, 'play_seconds', return_value=90):
            self.emit_as(clients, ids, intruder, 'play_card', {'card_id': card.id, 'extra_data': {'location': 'Yard'}})
        self.assertEqual('Yard', free.priority['location'])
        # Nothing on the busy phones changes when the card is played.
        self.assertEqual(own, busy.priority['assignment_id'])
        self.assertEqual('Hall', late.priority['location'])

        # Ten seconds later the busy crewmate finishes their own: the Rally task comes straight in,
        # with what is left of the Rally's time.
        late.priority['time_left'] = 999
        for _ in range(10):
            with game.state_lock:
                task_hand.priority_tick(game)
        self.complete(clients, ids, game, busy, own)
        self.assertEqual('Yard', busy.priority['location'])
        self.assertEqual(task_hand.PRIORITY_SECONDS - 10, busy.priority['time_left'])
        self.assertIsNone(busy.rally_pending)

        # The other one is still on theirs when the Rally runs out: it never arrives.
        for _ in range(task_hand.PRIORITY_SECONDS):
            with game.state_lock:
                task_hand.priority_tick(game)
        late.priority['time_left'] = 1
        with game.state_lock:
            task_hand.priority_tick(game)
        self.assertIsNone(late.priority)
        self.assertIsNone(late.rally_pending)

    def test_rally_is_dealt_only_with_a_lone_intruder(self):
        clients, room, ids, game = self.start()
        game.round_intruder_count = 1
        game.card_deck._build_deck()
        self.assertEqual(1, sum(1 for card in game.card_deck.cards if card.action == 'Rally'))
        game.round_intruder_count = 2
        game.card_deck._build_deck()
        self.assertEqual(0, sum(1 for card in game.card_deck.cards if card.action == 'Rally'))

    def test_intruders_left_is_hidden_after_a_late_join(self):
        clients, room, ids, game = self.start()
        self.assertEqual(1, game.intruders_left())
        game.late_joins = 1
        self.assertIsNone(game.intruders_left())
