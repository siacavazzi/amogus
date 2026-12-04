import os
import logging
import time
from threading import Thread, Lock
from assets.game import Game
from assets.taskHandler import TaskHandler
from assets.sonosHandler import GameSpeaker
from assets.stats_tracker import StatsTracker
from assets.dashboard_report import EventLogIndex
from assets.room_codes import random_room_code, clean_room_code, canonical_room_code


# A room closes after 3 hours with no game activity (any command, broadcast or
# round change refreshes it). A finished game closes 3 hours after it ended.
ROOM_TIMEOUT_SECONDS = 3 * 60 * 60
# A lobby or results screen counts as in use while a screen is connected and something
# happened this recently. Older rooms are idle: still open, waiting for the 3-hour timeout.
LIVE_ACTIVITY_SECONDS = 15 * 60


class GameManager:
    """
    Manages multiple concurrent game instances.
    Each game is identified by a unique room code.
    """

    def __init__(self, socketio, speaker, config, stats_path=None, selfie_store=None):
        self.socketio = socketio
        self.speaker = speaker
        self.config = config
        self.games = {}  # {room_code: Game}
        self.round_end_listeners = []  # Called with the game after each round's end stats
        self.player_to_game = {}  # {player_id: room_code}
        self.sid_to_game = {}  # {socket_sid: room_code}
        self.lock = Lock()
        self.selfie_store = selfie_store

        # Persistent usage stats
        if stats_path is None:
            stats_path = os.path.join(os.path.dirname(__file__), '..', 'stats.json')
        self.stats_tracker = StatsTracker(stats_path)

        # Start cleanup thread for inactive games
        self._start_cleanup_thread()

    def _generate_room_code(self, length=4):
        """Generate a unique room code."""
        return random_room_code(self.games, length)

    def create_game(self, sid, acquisition=None, synthetic=False):
        """Create a new game and return the room code."""
        with self.lock:
            room_code = self._generate_room_code()
            
            # Create locations list
            locations = self.config['LOCATIONS'].copy()
            locations.append("Other")
            
            # Create a task handler for this game
            task_handler = TaskHandler(locations)
            # Clear default tasks - players must load a task list or create tasks collaboratively
            task_handler.tasks = []
            
            # Create a per-game speaker for Sonos connectors
            game_speaker = GameSpeaker(self.socketio, room_code)
            
            # Create the game instance
            game = Game(
                socket=self.socketio,
                task_handler=task_handler,
                speaker=game_speaker,
                task_ratio=self.config['TASK_RATIO'],
                meltdown_time=self.config['MELTDOWN_TIME'],
                code_percent=self.config['CODE_PERCENT'],
                locations=locations,
                vote_time=self.config['VOTE_TIME'],
                card_draw_probability=self.config['CARD_DRAW_PROBABILITY'],
                numIntruders=self.config['NUMBER_OF_INTRUDERS'],
                starting_cards=self.config['STARTING_CARDS'],
                vote_threshold=self.config['VOTE_THRESHOLD'],
                room_code=room_code,  # Pass room code for scoped emissions
                auto_intruders=self.config.get('AUTO_INTRUDERS', False),
            )
            
            # Hook end-of-game reporting via Game's optional callback
            game.on_end_callback = self._round_ended
            game.on_abort_callback = self.stats_tracker.record_round_abandoned
            # Looked up per call: tests swap the tracker after the manager exists.
            game.on_event_callback = lambda event, room, player_id=None, **fields: \
                self.stats_tracker.record_event(event, room, player_id, **fields)
            game.acquisition = StatsTracker.normalize_acquisition(acquisition)
            game.synthetic = synthetic

            self.games[room_code] = game
            self.sid_to_game[sid] = room_code

        # Record outside the lock (StatsTracker has its own lock)
        self.stats_tracker.record_game_created(room_code, game.acquisition, game)
        return room_code, game

    def _round_ended(self, game):
        """End-of-round stats, then anything else that wants to know (the group score)."""
        self.stats_tracker.record_game_ended(game)
        for listener in list(self.round_end_listeners):
            try:
                listener(game)
            except Exception:
                logging.getLogger('app_logger').exception('Round end listener failed')

    def resolve_room_code(self, room_code):
        """The live room a typed code means: exact match first, then with look-alikes fixed."""
        typed = clean_room_code(room_code)
        if typed in self.games:
            return typed
        meant = canonical_room_code(typed)
        return meant if meant in self.games else typed

    def get_game(self, room_code):
        """Get a game by room code."""
        return self.games.get(self.resolve_room_code(room_code))

    def get_game_by_player_id(self, player_id):
        """Get the game a player belongs to."""
        room_code = self.player_to_game.get(player_id)
        if room_code:
            return self.games.get(room_code), room_code
        return None, None

    def get_game_by_sid(self, sid):
        """Get the game associated with a socket ID."""
        room_code = self.sid_to_game.get(sid)
        if room_code:
            return self.games.get(room_code), room_code
        return None, None

    def register_player(self, player_id, room_code, sid):
        """Register a player to a game."""
        with self.lock:
            self.player_to_game[player_id] = room_code
            self.sid_to_game[sid] = room_code
        # Track unique players across all games
        if not getattr(self.games.get(room_code), 'synthetic', False):
            self.stats_tracker.record_player_seen(player_id)

    def unregister_sid(self, sid):
        """Remove a socket ID mapping (on disconnect)."""
        with self.lock:
            if sid in self.sid_to_game:
                del self.sid_to_game[sid]

    def update_sid(self, player_id, new_sid):
        """Update socket ID for a player (on reconnect)."""
        with self.lock:
            room_code = self.player_to_game.get(player_id)
            if room_code:
                self.sid_to_game[new_sid] = room_code

    def unregister_player(self, player_id):
        """Remove a player from tracking."""
        with self.lock:
            if player_id in self.player_to_game:
                del self.player_to_game[player_id]

    def remove_game(self, room_code, reason='room_removed'):
        """Remove a game (alias for delete_game)."""
        self.delete_game(room_code, reason)

    def delete_game(self, room_code, reason='room_removed'):
        """Delete a game and clean up all references."""
        with self.lock:
            if room_code not in self.games:
                return
            
            game = self.games[room_code]
            
            # Remove player mappings
            players_to_remove = [
                pid for pid, rc in self.player_to_game.items() 
                if rc == room_code
            ]
            for pid in players_to_remove:
                del self.player_to_game[pid]
            
            # Remove sid mappings
            sids_to_remove = [
                sid for sid, rc in self.sid_to_game.items() 
                if rc == room_code
            ]
            for sid in sids_to_remove:
                del self.sid_to_game[sid]
            
            # Delete the game
            del self.games[room_code]
            print(f"Game {room_code} deleted")
        with game.state_lock:
            if self.selfie_store:
                for player in game.players + game.waiting_players:
                    self.selfie_store.delete(player.selfie)
                    player.selfie = None
            meeting, meltdown = getattr(game, 'meeting', None), getattr(game, 'active_meltdown', None)
            if meeting:
                meeting.log_end('room_closed')
            if meltdown and meltdown.meltdown_active:
                meltdown.log_end('room_closed')
            try:
                self.stats_tracker.record_room_closed(game, reason)
            except Exception:
                logging.getLogger('app_logger').exception('Room close stats write failed')

    def get_all_games(self):
        """Get info about all active games."""
        return {
            code: {
                'player_count': len(game.players),
                'running': game.game_running,
                'created': getattr(game, 'created_at', None)
            }
            for code, game in self.games.items()
        }

    def get_admin_stats(self, task_list_count=None):
        """Build a snapshot of usage stats for the admin dashboard."""
        snapshot = self.stats_tracker.snapshot()
        now = time.time()
        day_seconds = 24 * 60 * 60

        completed = snapshot['completed_games']
        completed_today = [g for g in completed if g.get('ended_at') and now - g['ended_at'] <= day_seconds]

        durations = [g['duration_seconds'] for g in completed
                     if g.get('duration_basis') == 'round_start' and g.get('duration_seconds') is not None]
        avg_duration = int(sum(durations) / len(durations)) if durations else None
        setup_times = [g['setup_seconds'] for g in snapshot['round_history'] if g.get('setup_seconds') is not None]

        live_games = self.live_rooms(now)
        in_use = [g for g in live_games if g['status'] != 'idle']

        return {
            'generated_at': now,
            'report': self.dashboard_report(snapshot['game_feedback']),
            'totals': {
                'games_created': snapshot['total_games_created'],
                'games_completed': snapshot['total_games_completed'],
                'unique_players': snapshot['unique_player_ids_count'],
                'saved_task_lists': task_list_count if task_list_count is not None else 0,
            },
            'today': {
                'games_completed': len(completed_today),
            },
            'live': {
                # Rooms in use: a round going, or a lobby with a connected screen and recent activity.
                'active_games': len(in_use),
                'playing': sum(1 for g in live_games if g['status'] == 'playing'),
                'lobby': sum(1 for g in live_games if g['status'] == 'lobby'),
                'idle': sum(1 for g in live_games if g['status'] == 'idle'),
                'players_in_games': sum(g['connected_players'] for g in in_use),
                'activity_window_seconds': LIVE_ACTIVITY_SECONDS,
                'games': live_games,
            },
            'averages': {
                'game_duration_seconds': avg_duration,
                'duration_sample_count': len(durations),
                'setup_seconds': int(sum(setup_times) / len(setup_times)) if setup_times else None,
            },
            'recent_games': list(reversed(completed[-25:])),
            'acquisition': sorted(snapshot['acquisition'], key=lambda row: row['rooms_created'], reverse=True),
            'acquisition_since': snapshot['acquisition_since'],
            'game_feedback': list(reversed(snapshot['game_feedback'][-25:])),
            'metrics': {
                'schema_version': snapshot['metrics_schema_version'], 'since': snapshot['metrics_since'],
                'event_counts': snapshot['event_counts'], 'failure_reasons': snapshot['failure_reasons'],
                'round_outcomes': snapshot['round_outcomes'],
                'recent_rounds': list(reversed(snapshot['round_history'][-25:])),
            },
        }

    def dashboard_report(self, feedback=()):
        """Day, week and 7/28-day numbers from the gameplay event log. None if the log can't be read."""
        path = self.stats_tracker.events_path
        index = getattr(self, '_event_index', None)
        if index is None or index.events_path != path:
            index = self._event_index = EventLogIndex(path)
        try:
            return index.report(feedback=feedback)
        except Exception:
            logging.getLogger('app_logger').exception('Dashboard report failed')
            return None

    def live_rooms(self, now=None):
        """Every open room, sorted playing, lobby, idle. Test rooms from the e2e runs stay out."""
        now = now or time.time()
        with self.lock:
            rooms = [(code, game) for code, game in self.games.items() if not getattr(game, 'synthetic', False)]
            sockets = {}
            for room_code in self.sid_to_game.values():
                sockets[room_code] = sockets.get(room_code, 0) + 1
        live = []
        for code, game in rooms:
            players = list(getattr(game, 'players', []))
            connected = sum(1 for player in players if getattr(player, 'active', False))
            last_activity = max(getattr(game, 'last_activity', 0) or 0, getattr(game, 'last_gameplay_at', 0) or 0)
            recent = now - last_activity < LIVE_ACTIVITY_SECONDS
            running = bool(getattr(game, 'game_running', False)) and not getattr(game, 'end_state', None)
            if running and (connected or recent):
                status = 'playing'
            elif sockets.get(code, 0) and recent:
                status = 'lobby'
            else:
                status = 'idle'
            live.append({
                'room_code': code,
                'status': status,
                'created_at': getattr(game, 'created_at', None),
                'last_activity': last_activity or None,
                'running': running,
                'in_meeting': bool(getattr(game, 'meeting', False)),
                'player_count': len(players),
                'connected_players': connected,
                'connected_sockets': sockets.get(code, 0),
                'has_reactor': bool(getattr(game, 'reactor_sids', None)),
                'round_number': getattr(game, 'round_number', 0),
                'has_ended': bool(getattr(game, 'end_state', None)),
                'end_state': getattr(game, 'end_state', None),
                'test_mode': bool(getattr(game, 'test_mode', False)),
                'task_list_applied': bool(getattr(game, 'task_list_applied', False)),
            })
        order = {'playing': 0, 'lobby': 1, 'idle': 2}
        return sorted(live, key=lambda g: (order[g['status']], -(g['last_activity'] or 0)))

    def photos_in_use(self):
        """Photo filenames that players in live rooms still point to."""
        in_use = set()
        for game in list(self.games.values()):
            with game.state_lock:
                for player in list(game.players) + list(game.waiting_players):
                    if player.selfie:
                        in_use.add(player.selfie)
        return in_use

    def _start_cleanup_thread(self):
        """Start a background thread to clean up inactive games."""
        def cleanup_loop():
            while True:
                time.sleep(300)  # Check every 5 minutes
                self._cleanup_inactive_games()
                if self.selfie_store:
                    self.selfie_store.sweep(self.photos_in_use())
                # Once a day after 08:00 UTC: history clean-up and the backup folder.
                history = getattr(self.stats_tracker, 'history', None)
                if history is not None:
                    history.daily()
        
        thread = Thread(target=cleanup_loop, daemon=True)
        thread.start()

    def _cleanup_inactive_games(self):
        """Recheck room activity under its lock before removal."""
        current_time = time.time()
        with self.lock:
            rooms = list(self.games.items())

        for room_code, game in rooms:
            with game.state_lock:
                if self.games.get(room_code) is not game:
                    continue
                last_activity = getattr(game, 'last_activity', current_time)
                inactive = current_time - last_activity > ROOM_TIMEOUT_SECONDS
                end_time = getattr(game, 'end_time', None)
                expired_end = bool(game.end_state and end_time and current_time - end_time > ROOM_TIMEOUT_SECONDS)
                if not inactive and not expired_end:
                    continue
                self.socketio.emit('room_disbanded', {
                    'message': 'Room closed due to inactivity'
                }, room=room_code)
                self.delete_game(room_code, reason='inactivity')
