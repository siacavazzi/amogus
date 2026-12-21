"""Round stats say who wrote the tasks and whether the room brought a list along (counts only)."""
from server.tests.integration_helpers import server_app
from server.tests.test_gameplay_event_log import EventLogTestCase


class TaskWritingTests(EventLogTestCase):
    def lobby(self, collaborative=True):
        clients, room, ids, game = self.setup_lobby(3)
        game.collaborative_mode = collaborative
        return clients, room, game

    def write(self, client, room, count):
        for n in range(count):
            client.emit('add_collaborative_task', {'room_code': room, 'task': {'task': f'Task {n}', 'location': 'Kitchen'}})
        self.drain(client)

    def test_a_host_writing_alone_is_one_writer_even_with_collaborative_mode_on(self):
        clients, room, game = self.lobby()
        self.write(clients[0], room, 4)
        self.assertEqual({'collaborative_mode': True, 'tasks_written_by_host': 4, 'tasks_written_by_others': 0,
                          'task_writers': 1, 'task_list_saved': False}, game.task_writing())

    def test_friends_writing_too_are_counted_once_each(self):
        clients, room, game = self.lobby()
        self.write(clients[0], room, 2)
        self.write(clients[1], room, 3)
        self.write(clients[2], room, 1)
        row = game.task_writing()
        self.assertEqual((2, 4, 3), (row['tasks_written_by_host'], row['tasks_written_by_others'], row['task_writers']))

    def test_refused_tasks_are_not_counted(self):
        clients, room, game = self.lobby(collaborative=False)
        self.write(clients[1], room, 2)
        self.assertEqual(0, game.task_writing()['task_writers'])

    def test_picking_a_list_starts_the_counts_again(self):
        clients, room, game = self.lobby()
        self.write(clients[1], room, 2)
        code = server_app.task_list_manager.create_task_list(
            'host-device', 'Mine', [{'task': 'Mop', 'location': 'Kitchen'}], ['Kitchen', 'Yard'])
        clients[0].emit('apply_task_list_to_game', {'room_code': room, 'task_list_code': code, 'picked_via': 'saved_game'})
        self.assertEqual('saved_game', game.task_list_via)
        self.assertEqual(0, game.task_writing()['task_writers'])

    def test_the_lobby_example_button_is_not_mistaken_for_a_saved_list(self):
        clients, room, game = self.lobby()
        clients[0].emit('add_example_tasks', {'room_code': room})
        self.assertEqual('example', game.task_list_via)

    def test_only_a_chosen_save_is_logged(self):
        clients, room, game = self.lobby()
        self.write(clients[0], room, 2)
        save = {'room_code': room, 'device_id': 'host-device', 'name': 'Ours'}
        clients[0].emit('save_collaborative_tasks', save)
        clients[0].emit('save_collaborative_tasks', save)  # The auto-save updates the same list.
        saved = self.tracker.named('task_list_saved')
        self.assertEqual(['lobby'], [row['how'] for row in saved])
        self.assertTrue(game.task_writing()['task_list_saved'])
