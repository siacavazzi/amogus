import eventlet
eventlet.monkey_patch()
import logging
import os
import secrets
import sys
import copy
import hashlib
import json
import re
import time
from functools import wraps
from uuid import uuid4
from assets import awards
from assets.room_protocol import metadata, minimum_tasks, start_error_detail, can_start_test, lobby_state, room_state
from flask import Flask, request, send_from_directory, abort, has_request_context
from flask_socketio import SocketIO, emit, join_room, leave_room, close_room
from flask_cors import CORS
from assets.game_manager import GameManager
from assets.stats_tracker import StatsTracker
from assets.room_codes import ROOM_CODE_ALPHABET, has_unused_letters, clean_room_code
from assets import client_info, task_hand
from assets.sonosHandler import SonosController
from assets.utils import *
from assets.taskHandler import *
from assets.task_list_manager import TaskListManager
from assets.accounts import AccountStore, owner_key
from assets.player_stats import PlayerStatsStore
from assets.auth_routes import AuthRoutes
from assets.game_links import GameLinks, clean_link_token
from assets.groups import GroupBook, GROUP_VIA
from assets.selfie_store import SelfieStore
from assets.version import VERSION, VERSION_INFO
from assets.spectator import record as record_spectator
from config import (
    LOCATIONS, VOTE_TIME, VOTE_THRESHOLD, MELTDOWN_TIME, CODE_PERCENT,
    NUMBER_OF_INTRUDERS, AUTO_INTRUDERS, CARD_DRAW_PROBABILITY, STARTING_CARDS, TASK_RATIO,
    SONOS_ENABLED, SPEAKER_VOLUME, IGNORE_BEDROOM_SPEAKERS
)

logger = setup_logging()
logger.info(f"Starting Sus Party {VERSION_INFO['channel']} server version {VERSION} (commit {VERSION_INFO['commit']}, built {VERSION_INFO['built_at']})")

# Serve React build files
CLIENT_BUILD_DIR = os.path.join(os.path.dirname(__file__), '..', 'client', 'build')

# Files are served by serve_client below. Flask's own static route would be /<path> too and win,
# answering 404 for /play and other app pages when the server runs without nginx (local play).
app = Flask(__name__, static_folder=CLIENT_BUILD_DIR, static_url_path='/_build')
CORS(app, resources={r"/*": {"origins": '*'}})
socketio = SocketIO(app, cors_allowed_origins="*")

# Configuration dictionary for game creation
game_config = {
    'LOCATIONS': LOCATIONS,
    'VOTE_TIME': VOTE_TIME,
    'VOTE_THRESHOLD': VOTE_THRESHOLD,
    'MELTDOWN_TIME': MELTDOWN_TIME,
    'CODE_PERCENT': CODE_PERCENT,
    'NUMBER_OF_INTRUDERS': NUMBER_OF_INTRUDERS,
    'AUTO_INTRUDERS': AUTO_INTRUDERS,
    'CARD_DRAW_PROBABILITY': CARD_DRAW_PROBABILITY,
    'STARTING_CARDS': STARTING_CARDS,
    'TASK_RATIO': TASK_RATIO,
}

# Shared speaker controller (disabled for hosted multi-game mode typically)
speaker = SonosController(enabled=SONOS_ENABLED, default_volume=SPEAKER_VOLUME, ignore_bedroom_speakers=IGNORE_BEDROOM_SPEAKERS)

# Rooms live in memory, so no photo on disk belongs to anyone after a restart.
SELFIES_DIR = os.path.join(os.path.dirname(__file__), 'selfies')
selfie_store = SelfieStore(SELFIES_DIR)
selfie_store.delete_all()

# Game manager handles multiple concurrent games
game_manager = GameManager(socketio, speaker, game_config, selfie_store=selfie_store)

# Task list manager for persistent task lists
task_list_manager = TaskListManager()
# What finished games played, so their old invite links can start the next game.
game_links = GameLinks(os.path.join(os.path.dirname(__file__), 'data', 'game_links.json'))
# Groups that come back from those links, with their score so far. Counts only, no people.
group_book = GroupBook(os.path.join(os.path.dirname(__file__), 'data', 'groups.json'))


# What a saved game link brings back besides the tasks. Locations come with the task list.
SAVED_SETTINGS = ('vote_time', 'vote_threshold', 'meeting_quorum', 'late_join_live', 'meltdown_time', 'code_percent',
                  'num_intruders', 'card_draw_probability', 'starting_cards', 'task_ratio', 'card_deck_preset',
                  'card_deck_counts')


def counts_for_group(game):
    """Real rounds only: no solo test games, at least 3 players (as in the stats). Automated test
    rooms keep a score too, so the browser tests can check it; the gameplay log leaves them out."""
    return not game.test_mode and len(game.players) >= 3


def group_room_started(game):
    """A room's first real round: count it for its group and note in the log whether the group is back."""
    if getattr(game, '_group_counted', False) or not counts_for_group(game):
        return
    game._group_counted = True
    game.group_return = group_book.room_started(game.group_id)
    game.group_log = group_book.log_id(game.group_id)


def group_round_ended(game):
    if getattr(game, '_group_counted', False) and not game.test_mode:
        group_book.round_ended(game.group_id, game.end_state)


game_manager.round_end_listeners.append(lambda game: group_round_ended(game))


def live_group_room(group, exclude=None):
    """An open room this group is in right now, so a second friend's old link joins it instead of starting another."""
    if not group:
        return None
    for game in list(game_manager.games.values()):
        # An open room with someone still in it, or a room in setup for a few minutes (phones wait
        # there until the host opens it). A room everyone has left is not where the group is.
        if game.is_open:
            live = any(player.active for player in game.players)
        else:
            # A host who closed the page in setup has left it: the next friend starts a fresh room.
            live = (time.time() - getattr(game, 'created_at', 0) < 15 * 60
                    and is_sid_connected_to_room(game.creator_sid, game.room_code))
        if game.room_code != exclude and game.group_id == group and live:
            return {'room_code': game.room_code, 'link_token': game.link_token}
    return None

# Optional host accounts (Google or an email code) so saved lists follow the host to any device.
# Players never sign in. The socket learns who is signed in from the cookie on its handshake,
# or from a ticket after signing in on a page that's already connected.
account_store = AccountStore(os.path.join(os.path.dirname(__file__), 'data'))
account_by_sid = {}
# Game stats for signed-in players only (the "My stats" page). A phone that isn't signed in gets
# nothing recorded; see assets/player_stats.py.
player_stats = PlayerStatsStore(os.path.join(os.path.dirname(__file__), 'data'))
game_manager.round_end_listeners.append(player_stats.record_round)


def unbind_account_sids(account_id):
    for sid in [sid for sid, owner in account_by_sid.items() if owner == account_id]:
        account_by_sid.pop(sid, None)
    # A deleted account stops collecting stats at once, even in a round that's still going.
    for game in list(game_manager.games.values()):
        for player in list(game.players) + list(getattr(game, 'waiting_players', [])):
            if player.account_id == account_id:
                player.account_id = None
                player.stat_tally = {}


def link_account(player, sid):
    """Remember which account (if any) the phone playing as this player is signed in to."""
    if player is None:
        return
    account_id = account_by_sid.get(sid)
    if account_id != player.account_id:
        player.stat_tally = {}
    player.account_id = account_id


auth_routes = AuthRoutes(app, account_store, task_list_manager, channel=VERSION_INFO.get('channel', 'prod'),
                         on_account_deleted=unbind_account_sids, player_stats=player_stats)


def list_owner(data, key='player_id'):
    """Who owns task lists for this socket: the signed-in account, else the browser's device_id.

    A signed-in socket ignores the id the browser sends, so the server, not the page, decides
    whose lists these are. Signed-out browsers keep working with their device_id as before.
    """
    account_id = account_by_sid.get(request.sid)
    if account_id:
        return owner_key(account_id)
    value = data.get(key) if isinstance(data, dict) else None
    if not isinstance(value, str) or not value or value.startswith('acct:') or len(value) > 80:
        return None
    return value

client_metrics_by_sid = {}
# What the phone said about its last dropped connection, kept for the rejoin that follows.
last_drop_by_sid = {}
# Room entry attempts per socket, so a socket that gives up after errors can be counted.
entry_attempts_by_sid = {}
metric_counts_by_sid = {}
# How long a player can be offline before the room stops waiting for them: meetings and Play Again
# go on without them, and they aren't dealt into the next round. The host stays the host however
# long they are gone: a host who switched apps to send the invite lost the role after 20 s, and
# nobody knew who could start (YMXA, Nov 3 2026). Only tapping Leave hands the room on.
ABSENT_AFTER_SECONDS = 30
# Sockets from the automated end-to-end run. Their rooms stay out of usage stats and logs.
synthetic_sids = set()


def in_synthetic_request():
    """True while handling a socket event from the end-to-end run or a room it created."""
    try:
        if not has_request_context():
            return False
        sid = getattr(request, 'sid', None)
        if sid is None:
            return False
        game, _ = game_manager.get_game_by_sid(sid)
        return sid in synthetic_sids or getattr(game, 'synthetic', False)
    except Exception:
        return False


class SyntheticLogFilter(logging.Filter):
    """Drop routine log lines from the end-to-end run. Warnings and errors stay, tagged [e2e]."""

    def filter(self, record):
        if not in_synthetic_request():
            return True
        if record.levelno < logging.WARNING:
            return False
        if not getattr(record, 'e2e_tagged', False):
            record.msg, record.e2e_tagged = f'[e2e] {record.msg}', True
        return True


class SyntheticQuietStream:
    """Stdout that skips the gameplay debug prints made while handling the end-to-end run."""

    def __init__(self, stream):
        self.stream = stream

    def write(self, text):
        return len(text) if in_synthetic_request() else self.stream.write(text)

    def __getattr__(self, name):
        return getattr(self.stream, name)


for name in ('app_logger', 'assets.sonosHandler'):
    logging.getLogger(name).addFilter(SyntheticLogFilter())
sys.stdout = SyntheticQuietStream(sys.stdout)
selfie_tokens_by_sid = {}


# Flask route to serve selfie images
@app.route('/selfies/<filename>')
def serve_selfie(filename):
    """Serve a current room photo with a connection-specific access token."""
    sid = request.args.get('sid', '')
    provided = request.args.get('token', '')
    expected = selfie_tokens_by_sid.get(sid)
    if not expected or not secrets.compare_digest(provided.encode(), expected.encode()):
        abort(404)
    game, room_code = game_manager.get_game_by_sid(sid)
    if not game:
        abort(404)
    with game.state_lock:
        members = game.players + game.waiting_players
        viewer = (sid == game.creator_sid or game.is_reactor(sid)
                  or any(player.sid == sid and player.active for player in members))
        if (game_manager.get_game(room_code) is not game or not viewer
                or not any(player.selfie == filename for player in members)):
            abort(404)
        if selfie_store.expired(filename):
            selfie_store.delete(filename)
            abort(404)
        return send_from_directory(SELFIES_DIR, filename, mimetype='image/jpeg',
                                   conditional=False, etag=False, max_age=0)


@app.after_request
def protect_photo_response(response):
    if request.path.startswith('/selfies/'):
        response.headers['Cache-Control'] = 'private, no-store, max-age=0'
        response.headers['Referrer-Policy'] = 'no-referrer'
        response.headers['X-Content-Type-Options'] = 'nosniff'
        response.headers['X-Robots-Tag'] = 'noindex, noimageindex'
    return response


def get_game_and_player(player_id):
    """Helper to get game and player from player_id."""
    game, room_code = game_manager.get_game_by_player_id(player_id)
    if game:
        player = game.getPlayerById(player_id) or game.get_waiting_player(player_id)
        return game, player, room_code
    return None, None, None


# What a phone on the next-round waiting list may do. Everything else (tasks, meetings, votes,
# cards, meltdown codes) belongs to the round it isn't in, so the room refuses it quietly.
WAITING_LIST_COMMANDS = {'handle_room_state', 'handleRejoin', 'handle_disconnect', 'handle_join',
                         'handle_join_game', 'leave_room_handler', 'reset_game'}


def broadcast_lobby(game):
    if not game.game_running:
        socketio.emit('lobby_state', lobby_state(game), room=game.room_code)


def sendPlayerList(game, room_code, action='player_list'):
    game.emit_player_list(action)
    broadcast_lobby(game)


def get_min_tasks_needed(game):
    return minimum_tasks(game)


def record_usage(event, game=None, player_id=None, resolve_game=True, **fields):
    """Record allowlisted metadata without a gameplay dependency on stats writes."""
    try:
        # Background timers (an absence check) run without a socket request.
        sid = request.sid if has_request_context() else None
        if game is None and resolve_game:
            game, _ = game_manager.get_game_by_sid(sid)
        if sid in synthetic_sids or getattr(game, 'synthetic', False):
            return
        if event in OWN_DEVICE_EVENTS and game and player_id:
            remember_anon_device(game, player_id, sid)
        game_manager.stats_tracker.record_event(
            event, game, player_id, connection_id=sid,
            phase='ended' if game and game.end_state else 'round' if game and game.game_running else 'lobby',
            **client_metrics_by_sid.get(sid, {}), **fields)
    except Exception:
        logger.exception('Usage event write failed')


ANON_DEVICE_ID = re.compile(r'[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}')
ANON_DEVICE_STATUSES = {'created', 'stored', 'unsaved'}
# Events where the socket that sent them is the player's own phone, so the player can take its device ID.
OWN_DEVICE_EVENTS = {'player_joined', 'player_reconnected', 'session_resumed'}


def remember_anon_device(game, player_id, sid):
    """Keep the phone's device ID on the player, so round summaries can list who played."""
    device_id = client_metrics_by_sid.get(sid, {}).get('anon_device_id')
    player = game.getPlayerById(player_id) or game.get_waiting_player(player_id)
    if device_id and player:
        player.anon_device_id = device_id


def clean_anon_device(auth):
    """The random ID the browser keeps for usage stats (client/src/utils/anonDeviceId.js).

    Only a well-formed random UUID is kept, so nothing a person typed can arrive this way.
    """
    value = auth.get('anon_device_id') if isinstance(auth, dict) else None
    if not isinstance(value, str) or not ANON_DEVICE_ID.fullmatch(value):
        return {}
    status = auth.get('anon_device_status')
    return {'anon_device_id': value,
            'anon_device_status': status if status in ANON_DEVICE_STATUSES else None}


def clean_last_drop(value):
    """The phone's own account of its last dropped socket: was the page hidden, was it offline."""
    if not isinstance(value, dict):
        return None
    def seconds(key):
        number = value.get(key)
        return round(min(float(number), 86400), 1) if type(number) in (int, float) and number >= 0 else None
    return {
        'page_hidden': value.get('page_hidden') is True,
        'hidden_seconds': seconds('hidden_seconds'),
        'browser_offline': value.get('browser_offline') is True,
        'seconds_since_drop': seconds('seconds_since_drop'),
    }


def record_reconnect(game, player):
    disconnected_at = getattr(player, 'disconnected_at', None)
    record_usage('player_reconnected' if not player.active else 'session_resumed', game, player.player_id,
                 was_disconnected=not player.active, last_drop=last_drop_by_sid.get(request.sid),
                 recovery_seconds=round(max(0, time.time() - disconnected_at), 3) if disconnected_at else None)
    player.disconnected_at = None


def command_error(message, game=None, player=None, reason='condition_not_met'):
    record_usage('command_rejected', game, player.player_id if player else None,
                 command=(getattr(request, 'event', {}) or {}).get('message'), reason=reason)
    emit('error', {'message': message, 'reason': reason})
    result = {'ok': False, 'error': message, 'reason': reason}
    if game and (player or game.is_reactor(request.sid) or game.creator_sid == request.sid):
        result['state'] = room_state(game, player, request.sid)
    return result


def room_not_found_message(room_code):
    message = 'We cannot find this room. Check the code, or ask the host for a new invite.'
    if has_unused_letters(room_code):
        message += f' Room codes only use the letters {" ".join(ROOM_CODE_ALPHABET)}.'
    return message


ENTRY_METHODS = {'qr', 'share_link', 'invite_link', 'saved_link', 'typed', 'host_return'}


def entry_details(data, room_code):
    """How a phone reached a room: QR/link or typed, which try this is, and whether the code was fixed up."""
    method = data.get('entry_method') if isinstance(data, dict) else None
    typed = clean_room_code(data.get('room_code')) if isinstance(data, dict) else ''
    attempts = entry_attempts_by_sid.setdefault(request.sid, {'tries': 0, 'errors': []})
    attempts['tries'] += 1
    return {
        'entry_method': method if method in ENTRY_METHODS else 'unknown',
        'attempt': attempts['tries'],
        'code_corrected': bool(typed) and typed != room_code,
    }


def waiting_room(room_code):
    """The socket.io room for phones that tried a code before the host opened it."""
    return f'waiting-to-open:{room_code}'


LINK_ENTRY_METHODS = {'qr', 'share_link', 'invite_link', 'saved_link'}


def saved_game_for_link(token):
    """The list an old invite link brings back: made on first use, then reused."""
    entry = game_links.lookup(token)
    if not entry:
        return None
    code = entry.get('list_code')
    if not code or not task_list_manager.get_task_list(code):
        played = time.gmtime(entry['played_at'])
        name = f"Game from {time.strftime('%b', played)} {played.tm_mday}"
        code = task_list_manager.create_task_list('saved_game', name, entry['tasks'], entry['locations'],
                                                  source_template='saved_game')
        if not code:
            return None
        game_links.set_list_code(token, code)
    return {'code': code, 'played_at': entry['played_at'], 'task_count': len(entry['tasks'])}


def game_ended_error(room_code, token, details):
    """A link to a game that is over. With its token it offers that game's tasks for a new room,
    the group's score so far, and the group's room if a friend already started the next game."""
    saved = saved_game_for_link(token) if token else None
    group = game_links.group_of(token) if saved else None
    live = live_group_room(group, exclude=room_code if token else None)
    room_entry_error('game_ended', room_code, 'This game has ended. Start a new one.',
                     {**details, 'saved_game': bool(saved), 'group_room_live': bool(live)},
                     extra={'saved_game': saved, 'group_link': token if saved else None,
                            'group_recap': group_book.recap(group) if group else None, 'group_room': live})


def room_entry_error(code, room_code, message, details=None, extra=None):
    attempts = entry_attempts_by_sid.setdefault(request.sid, {'tries': 0, 'errors': []})
    attempts['errors'].append(code)
    del attempts['errors'][:-10]
    record_usage('join_rejected', game_manager.get_game(room_code),
                 resolve_game=False, room_code=room_code, reason=code,
                 command=(getattr(request, 'event', {}) or {}).get('message'), **(details or {}))
    emit('error', {
        'scope': 'room_entry', 'code': code,
        'room_code': room_code, 'message': message, **(extra or {}),
    })


def room_event(mutate=True, reconnect=False):
    """Serialize a room command and reject commands from an obsolete socket."""
    def decorate(handler):
        @wraps(handler)
        def wrapped(data=None, *args):
            payload = data if isinstance(data, dict) else {}
            player_id = payload.get('player_id')
            screen_game = game_manager.get_game(game_manager.resolve_room_code(payload.get('room_code')))
            if player_id and screen_game and screen_game.is_reactor(request.sid):
                # A big screen speaks for the room, not for a phone. Its browser can still hold a
                # player_id from playing on it, and that phone's socket isn't this one.
                player_id = None
                data = {key: value for key, value in payload.items() if key != 'player_id'}
            game, player, room = get_game_and_player(player_id) if player_id else (None, None, None)
            requested_room = game_manager.resolve_room_code(payload.get('room_code'))
            if not game and requested_room:
                game, room = game_manager.get_game(requested_room), requested_room
            if not game:
                game, room = game_manager.get_game_by_sid(request.sid)
            if not game:
                return handler(data, *args) if data is not None else handler(*args)
            with game.state_lock:
                if game_manager.get_game(room) is not game:
                    return command_error('The room no longer exists.', reason='room_removed')
                if requested_room and requested_room != room:
                    return command_error('The command belongs to another room.', reason='wrong_room')
                if player is not None and player.waiting and handler.__name__ not in WAITING_LIST_COMMANDS:
                    return {'ok': False, 'error': 'You join at the start of the next round.', 'waiting': True}
                if not reconnect:
                    if player_id and (not player or player.sid != request.sid or not player.active):
                        return command_error('Reconnect before you send this command.', game, player, reason='obsolete_session')
                    if not is_sid_connected_to_room(request.sid, room):
                        return command_error('Join the room before you send this command.', game, player, reason='not_in_room')
                if mutate:
                    game.revision += 1
                    game.last_activity = time.time()
                result = handler(data, *args) if data is not None else handler(*args)
                if mutate and game_manager.get_game(room) is game:
                    broadcast_lobby(game)
                return result
        return wrapped
    return decorate


@socketio.on('get_room_state')
@room_event(mutate=False)
def handle_room_state(data):
    game, player, room = get_game_and_player(data.get('player_id'))
    if not game:
        game, room = game_manager.get_game_by_sid(request.sid)
    if not game:
        return command_error('Game session not found.')
    return {'ok': True, 'state': room_state(game, player, request.sid)}


def get_connected_player_ids(game, room_code):
    """Return player IDs whose current socket is still registered in this room."""
    return {
        player.player_id
        for player in game.players
        if player.sid and game_manager.sid_to_game.get(player.sid) == room_code
    }


def is_sid_connected_to_room(sid, room_code):
    return bool(sid and game_manager.sid_to_game.get(sid) == room_code)


def set_room_creator(game, room_code, player, notify=False, previous_host=None):
    """Assign the persistent room creator to a connected player."""
    game.creator_player_id = player.player_id
    game.creator_sid = player.sid
    logger.info(f"Set creator_player_id to {player.player_id} for room {room_code}")
    if notify:
        # Their phone says so, or nobody knows they're the one to start the game.
        socketio.emit('player_id', {
            'player_id': player.player_id, 'pic': player.pic, 'is_creator': True,
            'host_change': 'you_are_host', 'previous_host': previous_host.username if previous_host else None,
        }, to=player.sid)


def reassign_room_creator(game, room_code, previous_host=None):
    """Promote a remaining connected player when the current host leaves."""
    for player in game.players:
        if is_sid_connected_to_room(player.sid, room_code):
            set_room_creator(game, room_code, player, notify=True, previous_host=previous_host)
            logger.info(f"Reassigned room creator to {player.player_id} for room {room_code}")
            return player

    game.creator_player_id = None
    if not is_sid_connected_to_room(game.creator_sid, room_code):
        game.creator_sid = None
    logger.info(f"Room {room_code} has no connected player available for host reassignment")
    return None


def admin_required(handler):
    @wraps(handler)
    def protected(*args, **kwargs):
        expected = os.environ.get('ADMIN_PASSWORD')
        if not expected:
            return {'error': 'admin endpoint disabled (set ADMIN_PASSWORD env var)'}, 503
        provided = request.headers.get('X-Admin-Password') or request.args.get('password', '')
        if not secrets.compare_digest(provided.encode(), expected.encode()):
            return {'error': 'unauthorized'}, 401
        return handler(*args, **kwargs)
    return protected


@app.route('/api/games')
@admin_required
def list_games():
    """API endpoint to list all active games (for debugging/admin)."""
    return game_manager.get_all_games()


@app.route('/api/admin/stats')
@admin_required
def admin_stats():
    """Password-protected usage stats for the hidden /dashboard page.

    Auth: send the password in the `X-Admin-Password` header (or `?password=`
    query param). Set the `ADMIN_PASSWORD` env var on the server to enable.
    If `ADMIN_PASSWORD` is unset the endpoint stays disabled.
    """
    try:
        task_list_count = len(task_list_manager.index.get('code_to_name', {}))
    except Exception:
        task_list_count = 0

    return game_manager.get_admin_stats(task_list_count=task_list_count)


@app.route('/health')
def health_check():
    """Health check endpoint for load balancers and monitoring."""
    # Rooms that real people are in right now (test rooms left out), so a deploy can wait for
    # rounds to finish before it restarts the server and drops them.
    in_use = [game for game in list(game_manager.games.values())
              if not getattr(game, 'synthetic', False) and any(player.active for player in game.players)]
    # A round that has ended (win screen) keeps game_running on until Play Again or a reset,
    # so it is not counted: restarting then costs that group nothing.
    live = [game for game in in_use if round_in_progress(game)]
    return {
        'status': 'healthy',
        'games': len(game_manager.games),
        'rooms_in_use': len(in_use),
        'rounds_running': len(live),
        # What each live round is doing, so a waiting deploy can say what holds it.
        # No room codes: this page is public and a code lets anyone into the room.
        'live_rounds': [round_summary(game) for game in live],
        'version': VERSION,
    }, 200


def round_in_progress(game):
    return bool(game.game_running) and not game.end_state


def round_summary(game):
    meltdown = game.active_meltdown
    if game.meeting:
        state = 'meeting'
    elif meltdown and getattr(meltdown, 'meltdown_active', False):
        state = 'meltdown'
    else:
        state = 'tasks'
    started = getattr(game, 'round_started_at', None)
    return {
        'state': state,
        'players_connected': sum(1 for player in game.players if player.active),
        'minutes_in': round((time.time() - started) / 60) if started else None,
    }


@app.route('/api/group', methods=['POST'])
def group_summary():
    """The welcome back card's look-up: the group's score so far and a room it's playing in now.
    Only counts come back. The token is the group's own secret from its link, so it comes in the
    body: a query string would land in the web server's access log next to the IP address."""
    body = request.get_json(silent=True)
    token = clean_link_token(body.get('g') if isinstance(body, dict) else None)
    group = game_links.group_of(token) if token else None
    if not group:
        return {'recap': None, 'room': None}, 200, {'Cache-Control': 'no-store'}
    return {'recap': group_book.recap(group), 'room': live_group_room(group)}, 200, {'Cache-Control': 'no-store'}


@app.route('/api/version')
def version_info():
    """Which build of the server is running (shown on the /version page)."""
    return VERSION_INFO


# Catch-all route for React client - serves index.html for client-side routing
@app.route('/', defaults={'path': ''})
@app.route('/<path:path>')
def serve_client(path):
    """Serve the React client application."""
    # An unknown or wrong-method API address stays a 404, never the app's page.
    if path == 'api' or path.startswith('api/'):
        abort(404)
    # A real file, then a prerendered page (build/play/index.html), else the React shell,
    # the same order as nginx's try_files.
    if path and os.path.isfile(os.path.join(CLIENT_BUILD_DIR, path)):
        return app.send_static_file(path)
    page = os.path.join(path.strip('/'), 'index.html') if path.strip('/') else ''
    if page and os.path.isfile(os.path.join(CLIENT_BUILD_DIR, page)):
        return app.send_static_file(page)
    return app.send_static_file('index.html')


# ============ ROOM MANAGEMENT ============

@socketio.on('create_game')
def handle_create_game(data=None):
    """Create a new game room and return the room code."""
    create_room(data if isinstance(data, dict) else {})


def create_room(data, group_via=None):
    """A new room with this socket as its host. From a group's link it joins that group and starts
    with the settings that game was played with (the host can still change them)."""
    sid = request.sid
    acquisition = data.get('acquisition')
    room_code, game = game_manager.create_game(sid, acquisition, synthetic=sid in synthetic_sids)
    game.creator_sid = sid  # Track room creator
    game.host_token = secrets.token_urlsafe(16)
    # "Use this pack" on the task generator creates the room with the pack already loaded.
    game.last_setup_step = 'created'
    game.setup_origin = 'generator' if data.get('setup') == 'generated' else 'play_page'
    # Started from a group's link (an old invite, a saved game link, the welcome back card): same group.
    group = game_links.group_of(data.get('group_link'))
    if group:
        game.group_id = group
        via = group_via or data.get('group_via')
        game.group_via = via if via in GROUP_VIA else 'saved_link'
        apply_saved_settings(game, data.get('group_link'))
    record_usage('host_entered', game, flush=True, setup_origin=game.setup_origin, group_via=game.group_via,
                 **StatsTracker.normalize_visit(acquisition))
    join_room(room_code)

    logger.info(f"Game created with room code: {room_code}")
    emit('game_created', {'room_code': room_code, 'is_creator': True, 'host_token': game.host_token})
    emit('game_config', game.get_config())
    return game


def apply_saved_settings(game, token):
    """The settings the linked game last played with, so "Save this game" brings back the whole game."""
    entry = game_links.lookup(token) or {}
    settings = {key: value for key, value in (entry.get('settings') or {}).items() if key in SAVED_SETTINGS}
    if not settings:
        return
    try:
        game.update_config(settings)
    except (TypeError, ValueError):
        logger.warning('Saved settings could not be applied to a new room')


@socketio.on('open_saved_game')
def handle_open_saved_game(data=None):
    """A "Save this game" link opened: join the group's room if it is on now, else (with create)
    open a new room with this phone as host. One step on the server, so two friends tapping the
    link at once land in the same room instead of starting two."""
    data = data if isinstance(data, dict) else {}
    if game_manager.get_game_by_sid(request.sid)[0]:
        # This page already got back into a room (its saved session): leave it there.
        return {'action': 'busy'}
    group = game_links.group_of(data.get('group_link'))
    live = live_group_room(group)
    if live:
        return {'action': 'join', **live}
    if data.get('create') is not True:
        return {'action': 'none'}
    via = data.get('group_via') if data.get('group_via') in GROUP_VIA else 'saved_link'
    create_room(data, group_via=via)
    return {'action': 'created'}


@socketio.on('get_game_config')
@room_event(mutate=False)
def handle_get_game_config(data):
    """Get the current game configuration."""
    room_code = game_manager.resolve_room_code(data.get('room_code')) if data else None
    
    if not room_code:
        room_code = game_manager.sid_to_game.get(request.sid)
    
    game = game_manager.get_game(room_code)
    if game:
        emit('game_config', game.get_config())


@socketio.on('update_game_config')
@room_event()
def handle_update_game_config(data):
    """Update game configuration (only room creator can do this)."""
    sid = request.sid
    room_code = game_manager.resolve_room_code(data.get('room_code'))
    config = data.get('config', {})
    
    game = game_manager.get_game(room_code)
    if not game:
        emit('error', {'message': 'Game not found'})
        return
    
    if game.creator_sid != sid:
        emit('error', {'message': 'Only the room creator can change settings'})
        return
    
    if game.game_running:
        emit('error', {'message': 'Cannot change settings while game is running'})
        return
    
    before = game.get_config()
    game.update_config(config)
    record_settings_change(game, before, game.get_config())
    logger.info(f"Game {room_code} config updated: {config}")
    emit('game_config', game.get_config())
    socketio.emit('task_locations', game.locations, room=room_code)


LOGGED_SETTINGS = ('vote_time', 'vote_threshold', 'meeting_quorum', 'late_join_live', 'meltdown_time', 'code_percent',
                   'num_intruders', 'card_draw_probability', 'starting_cards', 'task_ratio', 'card_deck_preset')


def record_settings_change(game, before, after):
    """Which host settings moved. Location names are the host's words, so only their count goes in."""
    changed = {key: after[key] for key in LOGGED_SETTINGS if before.get(key) != after.get(key)}
    locations_changed = before.get('locations') != after.get('locations')
    deck_changed = before.get('card_deck_counts') != after.get('card_deck_counts')
    if changed or locations_changed or deck_changed:
        record_usage('settings_changed', game, changed=changed, location_count=len(after.get('locations') or []),
                     locations_changed=locations_changed, card_counts_changed=deck_changed)


@socketio.on('open_room')
@room_event()
def handle_open_room(data):
    """Open the room for other players to join."""
    sid = request.sid
    room_code = game_manager.resolve_room_code(data.get('room_code'))
    
    game = game_manager.get_game(room_code)
    if not game:
        emit('error', {'message': 'Game not found'})
        return
    
    if game.creator_sid != sid:
        emit('error', {'message': 'Only the room creator can open the room'})
        return
    
    if not game.is_open:
        game.room_opened_at = time.time()
        game.last_setup_step = 'opened'
        record_usage('room_opened', game, flush=True,
                     setup_seconds=round(max(0, time.monotonic() - game.lobby_started_monotonic), 3))
        # "Create Tasks with Group" opens with no list: everyone writes the tasks, as promised.
        # A host with no saved lists of their own also starts with everyone adding tasks.
        # Either way the host can turn it off in the lobby.
        if (not game.task_list_applied and not game.collaborative_tasks) or data.get('group_tasks') is True:
            game.collaborative_mode = True
    game.is_open = True
    logger.info(f"Room {room_code} is now open for players")
    emit('room_opened', {'room_code': room_code})
    # Phones that tried the code early join now (their own join_game, so every check still runs).
    socketio.emit('room_now_open', {'room_code': room_code}, room=waiting_room(room_code))
    close_room(waiting_room(room_code))
    emit('task_locations', game.locations)


@socketio.on('join_game')
@room_event(reconnect=True)
def handle_join_game(data):
    """Join an existing game room by room code."""
    sid = request.sid
    room_code = game_manager.resolve_room_code(data.get('room_code'))
    player_id = data.get('player_id')  # Optional: for reconnecting players
    details = entry_details(data, room_code)
    link_token = clean_link_token(data.get('link_token'))

    game = game_manager.get_game(room_code)
    if link_token and game and link_token != game.link_token:
        # The code was reused by another group since this link was sent: never join strangers.
        game = None
    if not game:
        logger.warning(f"Join attempt for non-existent room: {room_code}")
        if link_token or details['entry_method'] in LINK_ENTRY_METHODS:
            game_ended_error(room_code, link_token, details)
        else:
            room_entry_error('room_not_found', room_code, room_not_found_message(room_code), details)
        return
    
    # The host coming back to setup (a dropped connection or a reload) before they have a player.
    host_token = data.get('host_token')
    host_returning = bool(
        isinstance(host_token, str) and game.host_token and game.creator_player_id is None
        and secrets.compare_digest(host_token, game.host_token)
    )

    if not game.is_open and not host_returning:
        # Friends often type the code while the host is still on the setup screen. Hold them
        # in a waiting room and tell them the moment it opens, instead of bouncing them.
        join_room(waiting_room(room_code))
        room_entry_error('room_not_open', room_code,
                         "The host hasn't opened this room yet. You'll join as soon as they do.", details,
                         extra={'waiting': True, 'entry_method': details['entry_method']})
        logger.warning(f"Join attempt for not-yet-open room: {room_code}")
        return
    
    # A round in progress no longer turns phones away: they go on the next-round waiting list.
    round_running = bool(game.game_running)

    join_room(room_code)
    game_manager.sid_to_game[sid] = room_code
    
    # Check if this player is the creator (for reconnecting players)
    is_creator = False
    if player_id and game.creator_player_id == player_id:
        is_creator = True
        game.creator_sid = sid  # Update the socket ID
        logger.info(f"Creator {player_id} reconnected to room {room_code}")
    elif host_returning:
        is_creator = True
        game.creator_sid = sid
        logger.info(f"Host returned to setup of room {room_code}")
    elif not round_running and game.creator_player_id is None and (
        sid == game.creator_sid or not is_sid_connected_to_room(game.creator_sid, room_code)
    ):
        is_creator = True
        game.creator_sid = sid
        logger.info(f"Creator socket refreshed for room {room_code}")
    
    emit('game_joined', {'room_code': room_code, 'is_creator': is_creator, 'is_open': game.is_open,
                         'round_running': round_running, 'waiting_count': len(game.waiting_players),
                         'late_join_live': game.late_join_live})
    emit('task_locations', game.locations)
    # Lets the avatar picker show which avatars are taken before this socket joins as a player.
    emit('game_data', {**metadata(game), 'action': 'player_list', 'list': game.player_view()})
    attempts = entry_attempts_by_sid.pop(request.sid, {'errors': []})
    record_usage('room_entered', game, is_creator=is_creator, round_running=round_running, **details,
                 errors_before=len(attempts['errors']), error_reasons_before=sorted(set(attempts['errors'])))
    logger.info(f"Client {sid} joined room {room_code}, is_creator={is_creator}")


# ============ SONOS CONNECTOR ============

@socketio.on('sonos_join')
def handle_sonos_join(data):
    """Handle a Sonos connector joining a game room."""
    sid = request.sid
    room_code = game_manager.resolve_room_code(data.get('room_code')) if data else None
    
    if not room_code:
        emit('sonos_error', {'message': 'Room code is required'})
        return
    
    game = game_manager.get_game(room_code)
    if not game:
        emit('sonos_error', {'message': f'Game room {room_code} not found'})
        return
    
    # Join the special Sonos room for this game
    sonos_room = f"sonos_{room_code}"
    join_room(sonos_room)
    
    logger.info(f"Sonos connector {sid} joined room {room_code}")
    emit('sonos_joined', {'room_code': room_code, 'message': f'Connected to game {room_code}'})


@socketio.on('register_reactor')
@room_event(reconnect=True)
def handle_register_reactor(data):
    """Register a desktop client as the reactor for a game room."""
    sid = request.sid
    room_code = game_manager.resolve_room_code(data.get('room_code')) if data else None
    
    # Try to get room from data or from sid mapping
    if not room_code:
        room_code = game_manager.sid_to_game.get(sid)
    
    if not room_code:
        emit('error', {'message': 'Not in a game room'})
        return
    
    game = game_manager.get_game(room_code)
    if not game:
        emit('error', {'message': 'Game not found'})
        return
    
    # The newest big screen takes over, mid-round too. After a wifi blink the server can still hold
    # the old socket for up to the ping timeout, and refusing the new one froze the big screen.
    # Register this client as the reactor
    game.add_reactor(sid)
    if not game.creator_player_id and game.creator_sid not in game_manager.sid_to_game:
        game.creator_sid = sid
    
    # Join the Socket.IO room so reactor receives room-wide events
    join_room(room_code)
    game_manager.sid_to_game[sid] = room_code
    
    logger.info(f"Reactor registered for room {room_code} (sid: {sid})")
    emit('reactor_registered', {
        'room_code': room_code,
        'is_open': game.is_open,
        'is_creator': game.creator_sid == sid,
    })
    emit('task_locations', game.locations)
    emit('game_data', {**metadata(game), 'action': 'rejoin', 'list': game.player_view()})
    
    # If game is running, send current game state to reactor
    if game.game_running:
        emit("game_start")
        emit("crew_score", {**metadata(game), "score": game.crew_score})
        emit("task_goal", game.taskGoal)
        if game.end_state:
            emit('end_game', {'result': game.end_state, 'stats': game.stats})
        emit('active_cards', [card.export() for card in game.card_deck.active_cards])
        if game.active_hack > 0:
            emit('hack', game.active_hack)
        if game.meeting and not game.end_state:
            emit('meeting', game.meeting.to_json())
            if game.meeting.stage == 'voting':
                emit('vote_update', {
                    'votes': game.meeting.compute_vote_counts(),
                    'vetoVotes': len(game.meeting.veto_votes),
                })
        if game.denied_location:
            emit('active_denial', game.denied_location)
        if game.intruders_revealed:
            intruders = [player for player in game.players if player.sus and player.alive]
            emit('intruders_revealed', {
                'intruder_names': [player.username for player in intruders],
                'intruder_ids': [player.player_id for player in intruders],
            })
        if game.active_meltdown:
            emit("meltdown_update", game.active_meltdown.time_left)
            emit('codes_needed', max(game.active_meltdown.codes_needed - game.active_meltdown.codes_entered, 0))
    emit('room_state', room_state(game, sid=sid))


# ============ PHONE-SIDE METRICS ============

SETUP_STEPS = {'tasklist', 'settings'}
END_SCREEN_ACTIONS = {'host_your_own', 'play_again', 'feedback_shown', 'feedback_open', 'feedback_sent',
                      'feedback_later', 'feedback_snoozed', 'feedback_abandoned', 'feedback_kept_open', 'how_to_play',
                      'save_game_shared', 'save_game_copied', 'install_shown', 'install_added', 'install_dismissed'}
IN_APP_ACTIONS = {'shown', 'already_dismissed', 'open_browser', 'copy_link', 'keep_playing'}
IN_APP_APPS = {'wechat', 'messenger', 'instagram', 'facebook', 'threads', 'tiktok', 'snapchat', 'reddit',
               'twitter', 'linkedin', 'pinterest', 'line', 'google_app', 'webview'}
CLIENT_METRICS_PER_SOCKET = 60


def clean_label(value, limit, pattern=r'[A-Za-z0-9_./:-]+'):
    return value[:limit] if isinstance(value, str) and re.fullmatch(pattern, value[:limit]) else None


@socketio.on('client_metric')
def handle_client_metric(data=None):
    """Allowlisted signals only the browser sees: setup screens, end-screen taps, uncaught errors."""
    if not isinstance(data, dict):
        return
    sent = metric_counts_by_sid.get(request.sid, 0)
    if sent >= CLIENT_METRICS_PER_SOCKET:
        return
    metric_counts_by_sid[request.sid] = sent + 1
    game, _ = game_manager.get_game_by_sid(request.sid)
    kind = data.get('kind')
    if kind == 'setup_step' and data.get('step') in SETUP_STEPS:
        if game and request.sid == game.creator_sid and not game.game_running:
            game.last_setup_step = data['step']
            record_usage('setup_step', game, step=data['step'])
    elif kind == 'end_screen_action' and data.get('action') in END_SCREEN_ACTIONS:
        record_usage('end_screen_action', game, action=data['action'])
    elif kind == 'client_error':
        # Error class, screen and minified location only: messages can quote what someone typed.
        record_usage('client_error', game, error_type=clean_label(data.get('error_type'), 40) or 'unknown',
                     screen=clean_label(data.get('screen'), 60), where=clean_label(data.get('where'), 80),
                     client_version=clean_label(data.get('client_version'), 40),
                     unhandled_rejection=data.get('unhandled_rejection') is True,
                     # Set when the crash guard caught a render error: it reloaded once, or showed its screen.
                     recovery=data.get('recovery') if data.get('recovery') in ('reload', 'crash_screen') else None)
    elif kind == 'in_app_browser' and data.get('action') in IN_APP_ACTIONS:
        # The phone opened the game inside Facebook, Reddit, X...: the pop-up asks to move to a real browser.
        record_usage('in_app_browser', game, action=data['action'],
                     app=data.get('app') if data.get('app') in IN_APP_APPS else 'unknown',
                     os=data.get('os') if data.get('os') in ('ios', 'android', 'other') else 'unknown')
    elif kind == 'page_translated':
        # A browser translator rewrote this phone's page; later events from it carry the language.
        lang = clean_label(data.get('lang'), 12, r'[A-Za-z-]+') or 'unknown'
        conflicts = data.get('dom_conflicts')
        client_metrics_by_sid.setdefault(request.sid, {})['translated_to'] = lang
        record_usage('page_translated', game, lang=lang,
                     dom_conflicts=min(conflicts, 10000) if type(conflicts) is int and conflicts >= 0 else None)


# ============ CONNECTION HANDLING ============

@socketio.on('connect')
def handle_connect(auth=None):
    token = secrets.token_urlsafe(32)
    selfie_tokens_by_sid[request.sid] = token
    emit('selfie_access', {'sid': request.sid, 'token': token})
    offset = auth.get('utc_offset_minutes') if isinstance(auth, dict) else None
    if isinstance(auth, dict) and auth.get('synthetic') is True:
        synthetic_sids.add(request.sid)
    client_metrics_by_sid[request.sid] = {
        **client_info.describe(request.headers.get('User-Agent', '')),
        'utc_offset_minutes': offset if type(offset) is int and -840 <= offset <= 840 else None,
    }
    translated_to = clean_label(auth.get('translated_to'), 12, r'[A-Za-z-]+') if isinstance(auth, dict) else None
    if translated_to:
        client_metrics_by_sid[request.sid]['translated_to'] = translated_to
    # The phone's browser language and the language the game chose ("en" when we have no translation).
    for key in ('device_lang', 'game_lang'):
        lang = clean_label(auth.get(key), 12, r'[A-Za-z-]+') if isinstance(auth, dict) else None
        if lang:
            client_metrics_by_sid[request.sid][key] = lang
    client_metrics_by_sid[request.sid].update(clean_anon_device(auth))
    last_drop = clean_last_drop(auth.get('last_drop') if isinstance(auth, dict) else None)
    if last_drop:
        last_drop_by_sid[request.sid] = last_drop
    account = auth_routes.account_from_cookie_header(request.cookies)
    if account:
        account_by_sid[request.sid] = account['id']
    record_usage('connection_opened', **({'last_drop': last_drop} if last_drop else {}))
    logger.info(f'Client connected: {request.sid}')
    # Don't auto-join any room on connect - client must create or join


@socketio.on_error_default
def handle_socket_error(error):
    logger.exception('Socket handler failed')
    event = (getattr(request, 'event', {}) or {}).get('message')
    record_usage('socket_error', command=event, reason=type(error).__name__, flush=True)
    emit('error', {'message': 'The action failed. Try again, or reconnect to the room.'})
    return {'ok': False, 'error': 'The action failed.'}


@socketio.on('rejoin')
@room_event(reconnect=True)
def handleRejoin(data):
    """Handle player reconnection to their game."""
    player_id = data.get('player_id')
    if not player_id:
        return
    
    game, player, room_code = get_game_and_player(player_id)
    if not game or not player:
        record_usage('reconnect_failed', reason='session_not_found')
        emit('rejoin_failed', {'message': 'Your previous session is no longer available. Ask the host for a new invite.'})
        return
    
    # Scanning the QR code again or tapping the invite twice opens a second tab with the same saved
    # player. The seat follows the tab the player is looking at: a tab that rejoins from the background
    # (its socket came back while hidden) does not take a seat that another tab is using, and a tab
    # that loses the seat is told, so it can say "open in another tab" instead of refusing every tap.
    # On prod one player's seat moved between 9 connections and their taps were refused for 23 min.
    tab_id = clean_label(data.get('tab_id'), 40, r'[A-Za-z0-9-]+')
    previous_sid = player.sid
    seat_in_use = bool(previous_sid and previous_sid != request.sid and player.active
                       and is_sid_connected_to_room(previous_sid, room_code))
    other_tab = seat_in_use and not (tab_id and tab_id == getattr(player, 'tab_id', None))
    if other_tab and data.get('hidden') is True:
        record_usage('reconnect_deferred', game, player.player_id, reason='open_elsewhere')
        emit('session_moved', {'room_code': room_code})
        return {'ok': False, 'error': 'This game is open in another tab.', 'reason': 'open_elsewhere'}

    logger.info(f"Player {player_id} rejoining room {room_code}, creator_player_id={game.creator_player_id}")
    record_reconnect(game, player)
    player.reconnect(request.sid)
    player.tab_id = tab_id
    if other_tab and not game.is_reactor(previous_sid):
        socketio.emit('session_moved', {'room_code': room_code}, to=previous_sid)
        leave_room(room_code, sid=previous_sid)
        game_manager.unregister_sid(previous_sid)
    link_account(player, request.sid)
    game_manager.update_sid(player_id, request.sid)
    join_room(room_code)

    if player.waiting:
        # Still waiting for the next round: none of the round's state is theirs to restore.
        emit('game_joined', {'room_code': room_code, 'is_creator': False, 'is_open': game.is_open,
                             'round_running': True, 'waiting_count': len(game.waiting_players),
                             'late_join_live': game.late_join_live})
        emit('task_locations', game.locations)
        emit('player_id', player_id_payload(player, False))
        game.emit_waiting_list()
        emit('room_state', room_state(game, player, request.sid))
        if game.admit_latecomers():
            return {'ok': True, 'state': room_state(game, player, request.sid)}
        return {'ok': True, 'state': room_state(game, player, request.sid)}
    
    # Check if this player is the creator
    is_creator = (player_id == game.creator_player_id)
    if is_creator:
        game.creator_sid = request.sid  # Update the socket ID
        logger.info(f"Creator {player_id} reconnected to room {room_code}")
    else:
        logger.info(f"Non-creator {player_id} rejoined room {room_code}")
    
    # Send current game state
    emit('game_joined', {'room_code': room_code, 'is_creator': is_creator, 'is_open': game.is_open})
    emit('task_locations', game.locations)
    sendPlayerList(game, room_code, "rejoin")
    
    if game.game_running:
        emit("game_start")
        emit("crew_score", {**metadata(game), "score": game.crew_score})
        emit("task_goal", game.taskGoal)
        
        if game.end_state:
            logger.info(f"Game over: {game.end_state}")
            emit("end_game", {'result': game.end_state, 'stats': game.stats})
        
        if len(game.card_deck.active_cards) > 0:
            game.card_deck.emit_active_cards()
        
        if game.active_hack > 0:
            emit("hack", game.active_hack)
            logger.debug(f"Active hack: {game.active_hack}")
        
        if game.meeting:
            emit("meeting", game.meeting.to_json())
            if game.meeting.stage == 'voting':
                game.meeting.emit_vote_counts()
            logger.debug("Meeting is active")
        
        if game.denied_location:
            emit('active_denial', game.denied_location)
        
        if game.intruders_revealed:
            # Re-send intruders revealed state
            intruder_names = [p.username for p in game.players if p.sus and p.alive]
            intruder_ids = [p.player_id for p in game.players if p.sus and p.alive]
            emit('intruders_revealed', {
                'intruder_names': intruder_names,
                'intruder_ids': intruder_ids,
                'message': f"TASKS COMPLETE! The intruder{'s are' if len(intruder_names) > 1 else ' is'}: {', '.join(intruder_names)}!"
            })
        
        if player.meltdown_code and game.active_meltdown:
            emit("meltdown_code", player.meltdown_code, to=player.sid)
            logger.debug(f"Sent meltdown code to player {player.player_id}")
        
        if player.get_task() or player.stolen:
            logger.info("Sending task to player")
            task_hand.emit_hand(game, player)

    emit('room_state', room_state(game, player, request.sid))
    return {'ok': True, 'state': room_state(game, player, request.sid)}


@socketio.on('disconnect')
@room_event(reconnect=True)
def handle_disconnect(reason=None):
    sid = request.sid
    logger.info(f"Client disconnected: {sid}")
    game, room_code = game_manager.get_game_by_sid(sid)
    player = game.getPlayerBySid(sid) if game else None
    disconnect_reason = reason if reason in {
        'transport close', 'transport error', 'ping timeout', 'client disconnect',
        'server disconnect', 'client namespace disconnect', 'server namespace disconnect',
    } else 'unknown'
    record_usage('connection_closed', game, player.player_id if player else None, reason=disconnect_reason)
    attempts = entry_attempts_by_sid.pop(sid, None)
    if attempts and attempts['errors'] and not player:
        # This phone tried a room, got only errors, and left: a lost player.
        record_usage('join_abandoned', game, attempts=attempts['tries'], errors=len(attempts['errors']),
                     last_reason=attempts['errors'][-1], error_reasons=sorted(set(attempts['errors'])))
    last_drop_by_sid.pop(sid, None)
    metric_counts_by_sid.pop(sid, None)
    client_metrics_by_sid.pop(sid, None)
    selfie_tokens_by_sid.pop(sid, None)
    account_by_sid.pop(sid, None)
    game_manager.unregister_sid(sid)
    if game:
        game.drop_reactor(sid)
    waiting = game.get_waiting_player(sid=sid) if game else None
    if waiting:
        waiting.disconnected_at = time.time()
        waiting.disconnect()
        game.emit_waiting_list()
        socketio.start_background_task(absence_timer, room_code, waiting.player_id, waiting.disconnected_at)
    player = game.getPlayerBySid(sid) if game else None
    if player:
        player.disconnected_at = time.time()
        player.disconnect()
        # A phone that slid ready and then locked stays ready: half of all drops are back
        # within 20 s, and un-readying them froze meetings on prod (Oct 27 - Nov 1 2026).
        if game.meeting and not game.end_state:
            game.try_start_voting()
        if game.end_state:
            count_play_again(game, room_code)
        sendPlayerList(game, room_code)
        socketio.start_background_task(absence_timer, room_code, player.player_id, player.disconnected_at)
    # Last, so the cleanup above is still recognised as end-to-end traffic
    synthetic_sids.discard(sid)


def absence_timer(room_code, player_id, disconnected_at):
    socketio.sleep(ABSENT_AFTER_SECONDS)
    mark_absent_if_still_gone(room_code, player_id, disconnected_at)


def mark_absent_if_still_gone(room_code, player_id, disconnected_at):
    """Stop waiting for a player who has stayed offline since disconnected_at."""
    game = game_manager.get_game(room_code)
    if not game:
        return False
    with game.state_lock:
        player = game.getPlayerById(player_id) or game.get_waiting_player(player_id)
        if (game_manager.get_game(room_code) is not game or not player or player.active
                or player.absent or player.disconnected_at != disconnected_at):
            return False
        player.absent = True
        game.revision += 1
        if player.waiting:
            # Kept on the list in case they come back; Start drops phones that are still gone.
            game.emit_waiting_list()
            return True
        logger.info(f"Player {player_id} in room {room_code} is offline; the room stops waiting for them")
        if game.meeting and not game.end_state:
            if game.meeting.stage == 'waiting':
                game.try_start_voting()
            elif game.meeting.stage == 'voting':
                game.meeting.on_player_death()  # re-checks whether everyone present has voted
        if game.end_state:
            count_play_again(game, room_code)
        if game_manager.get_game(room_code) is game:
            sendPlayerList(game, room_code)
        return True


def remove_players(game, room_code, players):
    for player in players:
        if player not in game.players:
            continue
        game.players.remove(player)
        selfie_store.delete(player.selfie)
        player.selfie = None
        if player.pic not in game.backgrounds and not any(other.pic == player.pic for other in game.players):
            game.backgrounds.append(player.pic)
        game_manager.unregister_player(player.player_id)
        logger.info(f"Removed {player.player_id} from room {room_code} (left={player.left}, absent={player.absent})")


def reset_room_to_lobby(game, room_code, reason, player_id=None):
    game._record_abandoned_round(reason)
    record_usage('round_reset', game, player_id, reason=reason, flush=True)
    # People who tapped Leave mid-round were kept so the round could finish; they go now.
    remove_players(game, room_code, [p for p in game.players if p.left])
    for p in game.players:
        p.reset()
    admit_waiting_list(game, room_code)
    game.reset_game_state(reason=reason)
    socketio.emit('game_reset', {'room_code': room_code}, room=room_code)
    sendPlayerList(game, room_code)


def count_play_again(game, room_code, player_id=None):
    """Count Play Again taps from connected phones; back to the lobby once all of them tapped."""
    connected_player_ids = get_connected_player_ids(game, room_code)
    game.reset_votes.intersection_update(connected_player_ids)
    if player_id and player_id in connected_player_ids:
        game.reset_votes.add(player_id)
    votes_needed = len(connected_player_ids)
    current_votes = len(game.reset_votes)
    socketio.emit('reset_vote_update', {
        'room_code': room_code,
        'current_votes': current_votes,
        'votes_needed': votes_needed,
        'voters': list(game.reset_votes)
    }, room=room_code)
    logger.info(f"Game {room_code}: Reset vote from {player_id}. {current_votes}/{votes_needed} votes.")
    if votes_needed > 0 and current_votes >= votes_needed:
        reset_room_to_lobby(game, room_code, 'unanimous_reset', player_id)
        logger.info(f"Game {room_code} has been reset to lobby (all players voted)")


# ============ PLAYER MANAGEMENT ============

MAX_NAME_LENGTH = 24  # Same cap as the name box on the join screen


def unique_name(game, username, player=None):
    """Number a repeated name (Sam, Sam 2) so votes and the player list can tell people apart."""
    taken = {other.username.casefold() for other in game.players + game.waiting_players if other is not player}
    name, number = username, 2
    while name.casefold() in taken:
        suffix = f' {number}'
        name = username[:MAX_NAME_LENGTH - len(suffix)] + suffix
        number += 1
    return name


@socketio.on('join')
@room_event(reconnect=True)
def handle_join(data):
    """Handle player joining/creating within a game room."""
    player_id = data.get('player_id')
    username = data.get('username')
    room_code = game_manager.resolve_room_code(data.get('room_code'))
    selfie_data = data.get('selfie')  # Base64 encoded image data
    pic = data.get('pic')  # Chosen avatar index; the server assigns a free one if missing or taken
    sid = request.sid

    username = ' '.join(username.split())[:MAX_NAME_LENGTH] if isinstance(username, str) else ''
    if not username:
        record_usage('join_rejected', resolve_game=False, reason='username_required', room_code=room_code, command='join')
        emit('error', {'message': 'Username is required'}, to=sid)
        logger.warning(f"Join attempt without username from SID: {sid}")
        return

    # If player_id is provided, try to reconnect
    if player_id:
        game, player, existing_room = get_game_and_player(player_id)
        if player:
            record_reconnect(game, player)
            player.reconnect(sid)
            player.tab_id = clean_label(data.get('tab_id'), 40, r'[A-Za-z0-9-]+')
            link_account(player, sid)
            player.username = unique_name(game, username, player)
            game_manager.update_sid(player_id, sid)
            join_room(existing_room)
            
            # Update creator_sid if this player is the creator
            is_creator = (player.player_id == game.creator_player_id)
            if is_creator:
                game.creator_sid = sid
                logger.info(f"Updated creator_sid to {sid} for room {existing_room}")
            
            logger.info(f"Player {player.username} (ID: {player.player_id}) reconnected, is_creator={is_creator}")
            emit('player_id', player_id_payload(player, is_creator), to=sid)
            if player.waiting:
                emit('room_state', room_state(game, player, sid), to=sid)
                game.emit_waiting_list()
                game.admit_latecomers()
                return
            sendPlayerList(game, existing_room)
            return

    # New player joining a room
    game = game_manager.get_game(room_code)
    if not game:
        room_entry_error('room_not_found', room_code, room_not_found_message(room_code))
        return

    if not game.is_open and sid != game.creator_sid:
        room_entry_error('room_not_open', room_code,
                         'This room is not open yet. Ask the host to open it, then try again.')
        return

    # Save selfie if provided
    selfie_filename = None
    if selfie_data:
        try:
            selfie_filename = selfie_store.save(selfie_data)
        except (ValueError, OSError):
            logger.warning('Photo upload failed. The player will use a default avatar.')

    if game.game_running:
        join_waiting_list(game, room_code, sid, username, selfie_filename, pic)
        return

    player = game.addPlayer(sid, unique_name(game, username), selfie_filename, pic=pic)
    player.tab_id = clean_label(data.get('tab_id'), 40, r'[A-Za-z0-9-]+')
    link_account(player, sid)
    game_manager.register_player(player.player_id, room_code, sid)
    join_room(room_code)
    
    # Bind the persistent creator player to the creator socket. If the original
    # creator socket is gone before a player exists, or the room was created on
    # the reactor (which never joins as a player), the next joining player hosts.
    if game.creator_player_id is None and (
        sid == game.creator_sid
        or not is_sid_connected_to_room(game.creator_sid, room_code)
        or (game.reactor_sid is not None and game.creator_sid == game.reactor_sid)
    ):
        set_room_creator(game, room_code, player)
    
    # Check if this player is the creator
    is_creator = (player.player_id == game.creator_player_id)
    record_usage('player_joined', game, player.player_id, is_creator=is_creator,
                 player_count=len(game.players), flush=True)
    
    emit('player_id', player_id_payload(player, is_creator), to=sid)
    logger.info(f"New player {username} joined room {room_code} with ID {player.player_id}, is_creator={is_creator}")
    
    # Send player list to all players in the room
    sendPlayerList(game, room_code)
    
    # Also send directly to the joining player to avoid race condition
    player_list = game.player_view(player)
    emit('game_data', {**metadata(game), 'action': 'player_list', 'list': player_list}, to=sid)


def player_id_payload(player, is_creator):
    payload = {'player_id': player.player_id, 'pic': player.pic, 'is_creator': is_creator}
    if player.waiting:
        payload.update(waiting=True, username=player.username, selfie=player.selfie,
                       joins_when=player_game_joins_when(player))
    return payload


def player_game_joins_when(player):
    game, _ = game_manager.get_game_by_player_id(player.player_id)
    return game.waiting_joins_when() if game else 'next_round'


def join_waiting_list(game, room_code, sid, username, selfie_filename, pic):
    """A phone that arrived mid-round: on the waiting list now, dealt in at the next round."""
    player = game.add_waiting_player(sid, unique_name(game, username), selfie_filename, pic=pic)
    link_account(player, sid)
    game_manager.register_player(player.player_id, room_code, sid)
    join_room(room_code)
    record_usage('player_joined', game, player.player_id, is_creator=False, waiting_for_next_round=True,
                 player_count=len(game.players), waiting_count=len(game.waiting_players), flush=True)
    logger.info(f"New player {username} joined the waiting list of room {room_code} with ID {player.player_id}")
    emit('player_id', player_id_payload(player, False), to=sid)
    emit('room_state', room_state(game, player, sid), to=sid)
    game.emit_waiting_list()
    # Straight into the round with a secret role, when the room allows it and it is safe now.
    game.admit_latecomers()


def admit_waiting_list(game, room_code):
    """Back in the lobby: the waiting phones become ordinary players for the next round."""
    admitted = game.admit_waiting_players()
    for player in admitted:
        record_usage('waiting_player_admitted', game, player.player_id, was_connected=player.active,
                     player_count=len(game.players), flush=True)
        if player.sid:
            socketio.emit('player_id', player_id_payload(player, False), to=player.sid)
    if admitted and game.creator_player_id is None:
        reassign_room_creator(game, room_code)
    if admitted:
        game.emit_waiting_list()
    return admitted


FEEDBACK_RATINGS = {'fun', 'okay', 'needs_work'}
# A phone may still be writing when the group's Play Again sends the room back to the lobby.
FEEDBACK_AFTER_RESET_SECONDS = 15 * 60


def feedback_rejected(game, reason, error):
    # The reason label only: never the rating or the comment.
    record_usage('feedback_rejected', game, reason=reason)
    return {'ok': False, 'error': error}


def feedback_round(game, round_id):
    """(submitters, ended_round) for the round this feedback is about, or None if it can't take feedback now."""
    if game.end_state and round_id == game.round_id:
        return game.feedback_submitters, None
    ended = game.last_ended_round
    # The room was reset after the round ended; accept it until the next round ends or 15 minutes pass.
    if (ended and not game.end_state and round_id == ended['round_id']
            and time.monotonic() - ended['reset_at'] <= FEEDBACK_AFTER_RESET_SECONDS):
        return ended['feedback_submitters'], ended
    return None


@socketio.on('submit_feedback')
@room_event(mutate=False)
def handle_game_feedback(data=None):
    """Optional end-of-round feedback from a phone: a rating, a comment, or both."""
    data = data if isinstance(data, dict) else {}
    game, _ = game_manager.get_game_by_sid(request.sid)
    if not game:
        return feedback_rejected(None, 'no_room', 'Rejoin the room before you send feedback.')
    player = game.getPlayerBySid(request.sid)
    if not ((player and player.active) or request.sid == game.creator_sid):
        return feedback_rejected(game, 'not_player', 'Only players in this game can send feedback.')
    target = feedback_round(game, data.get('round_id'))
    if target is None:
        return feedback_rejected(game, 'wrong_round', 'Give feedback after this round ends.')
    submitters, ended_round = target
    rating = data.get('rating')
    comment = data.get('comment', '')
    if rating is not None and (not isinstance(rating, str) or rating not in FEEDBACK_RATINGS):
        return feedback_rejected(game, 'invalid', 'Choose one of the available ratings.')
    if not isinstance(comment, str) or len(comment) > 1000:
        return feedback_rejected(game, 'invalid', 'Keep the comment within 1,000 characters.')
    comment = comment.strip()
    if rating is None and not comment:
        return feedback_rejected(game, 'invalid', 'Add a rating or a comment.')
    submitter = player.player_id if player else 'host'
    if submitter in submitters:
        return {'ok': True}
    if not game_manager.stats_tracker.record_game_feedback(game, rating, comment, ended_round=ended_round):
        return feedback_rejected(game, 'save_failed', 'Feedback did not save. Try again.')
    submitters.add(submitter)
    # The gameplay log carries room codes, so it only learns that feedback was saved: never the rating or text.
    record_usage('feedback_saved', game, after_reset=bool(ended_round))
    return {'ok': True}


# ============ GAME FLOW ============

def start_room(game, test_mode=False):
    if game.creator_sid != request.sid:
        record_usage('start_rejected', game, reason='not_host')
        return command_error('Only the host can start the game.')
    # Phones that have been gone past the grace period aren't dealt in; they can rejoin by invite.
    remove_players(game, game.room_code, [p for p in game.players if p.left or (p.absent and not p.active)])
    # A test game is only for rooms that are short on players. A full room starts normally.
    test_mode = bool(test_mode) and can_start_test(game)
    reason, error = start_error_detail(game, test_mode=test_mode)
    if error:
        record_usage('start_rejected', game, reason=reason, player_count=len(game.players),
                     task_count=len(game.collaborative_tasks), min_tasks=minimum_tasks(game))
        if len(game.collaborative_tasks) < minimum_tasks(game):
            socketio.emit('enter_task_creation', {**lobby_state(game), 'current_tasks': len(game.collaborative_tasks)}, room=game.room_code)
        return command_error(error)
    from assets.card import CardDeck
    game.begin_round()
    game.task_handler.tasks = [task.copy() for task in game.collaborative_tasks]
    game.task_creation_mode = False
    game.card_deck = CardDeck(game.locations, game.socket, game)
    game.game_running = True
    game.play_started_monotonic = time.monotonic()
    game.test_mode = test_mode
    game.assignRoles()
    for player in game.players:
        player.stat_tally = {}
    awards.reset_round(game)
    group_room_started(game)
    game_manager.stats_tracker.record_game_started(game)
    if not test_mode:
        config = game.get_config()
        game_links.remember(game.link_token, game.collaborative_tasks, game.locations, len(game.players),
                            group=game.group_id, settings={key: config[key] for key in SAVED_SETTINGS})
    record_usage('round_host_started', game, game.creator_player_id, test_mode=test_mode)
    for player in game.players:
        if not player.sus:
            game.assign_task(player)
    sendPlayerList(game, game.room_code, 'start_game')
    game.emit_to_room('game_start', metadata(game))
    socketio.emit('task_goal', game.taskGoal, room=game.room_code)
    # Tells the reactor whether latecomers join this round, for its "Late? Scan to join" corner.
    game.emit_waiting_list()
    for player in game.players:
        if player.sid:
            socketio.emit('room_state', room_state(game, player, player.sid), to=player.sid)
            if player.task:
                task_hand.emit_hand(game, player)
    task_hand.start_priority_clock(game)
    game.speaker.play_sound('theme')
    return {'ok': True}


@socketio.on('start_game')
@room_event()
def handle_start(data):
    game, player, room = get_game_and_player(data.get('player_id'))
    if not game:
        return command_error('Game not found.')
    return start_room(game, test_mode=data.get('test_mode'))


@socketio.on('test_switch_role')
@room_event()
def handle_test_switch_role(data):
    game, player, room = get_game_and_player(data.get('player_id'))
    if not game or not player:
        return command_error('Game not found.')
    if not game.switch_test_role(player):
        return command_error('You can only switch roles during a test game.', game, player)
    record_usage('test_role_switched', game, player.player_id, role='intruder' if player.sus else 'crew')
    sendPlayerList(game, game.room_code)
    socketio.emit('room_state', room_state(game, player, player.sid), to=player.sid)
    if player.task:
        task_hand.emit_hand(game, player)
    return {'ok': True, 'sus': player.sus}


@socketio.on('reset')
@room_event()
def reset_game(data):
    """Vote to reset a game - when all players vote, game resets to lobby."""
    sid = request.sid
    player_id = data.get('player_id') if isinstance(data, dict) else None
    room_code = game_manager.resolve_room_code(data.get('room_code')) if isinstance(data, dict) else None
    force = data.get('force', False) if isinstance(data, dict) else False
    
    game = None
    player = None
    
    # Try to find game by player_id first
    if player_id:
        game, player, room_code = get_game_and_player(player_id)
    
    # If no game found, try by room_code (for reactor)
    if not game and room_code:
        game = game_manager.get_game(room_code)
    
    # If still no game, try by sid
    if not game:
        game, room_code = game_manager.get_game_by_sid(sid)
    
    if not game:
        emit('error', {'message': 'Game not found'})
        return
    
    # If force reset (from reactor/host), reset immediately
    if force and sid != game.creator_sid and not game.is_reactor(sid):
        return command_error('Only the host or reactor can reset the game.')
    if force:
        reset_room_to_lobby(game, room_code, 'host_reset', player_id)
        logger.info(f"Game {room_code} has been force reset to lobby")
        return
    
    # Votes only mean "play again" on the game-over screen. A tap that arrives late (a phone
    # flushing queued taps after a stall) must not reset the lobby or the next round.
    if not game.end_state:
        return {'ok': False, 'error': 'The round has not ended.'}

    count_play_again(game, room_code, player_id)


@socketio.on('disband_room')
@room_event()
def disband_room(data):
    """Disband a room completely - all players return to main lobby."""
    sid = request.sid
    player_id = data.get('player_id') if isinstance(data, dict) else None
    room_code = game_manager.resolve_room_code(data.get('room_code')) if isinstance(data, dict) else None
    
    game = None
    
    # Try to find game by player_id first
    if player_id:
        game, player, room_code = get_game_and_player(player_id)
    
    # If no game found, try by room_code (for reactor)
    if not game and room_code:
        game = game_manager.get_game(room_code)
    
    # If still no game, try by sid
    if not game:
        game, room_code = game_manager.get_game_by_sid(sid)
    
    if not game:
        return
    
    if sid != game.creator_sid and not game.is_reactor(sid):
        return command_error('Only the host or reactor can close the room.')

    # Notify all clients to leave and go back to lobby
    socketio.emit('room_disbanded', {'message': 'Room has been closed'}, room=room_code)
    
    # Clean up the game
    game_manager.remove_game(room_code, reason='host_disband')
    logger.info(f"Room {room_code} has been disbanded")


@socketio.on('leave_room')
@room_event()
def leave_room_handler(data):
    """Handle a player or reactor leaving the room."""
    sid = request.sid
    player_id = data.get('player_id') if isinstance(data, dict) else None
    room_code = game_manager.resolve_room_code(data.get('room_code')) if isinstance(data, dict) else None
    
    game = None
    player = None
    
    # Try to find the game by player_id first
    if player_id:
        game, player, room_code = get_game_and_player(player_id)
    
    # If no player found, try by room_code (for reactor/desktop clients)
    if not game and room_code:
        game = game_manager.get_game(room_code)
    
    # If still no game, try by sid
    if not game:
        game, room_code = game_manager.get_game_by_sid(sid)
    
    if not game:
        emit('left_room')  # Still emit so client can reset
        return
    
    # Check if this is the reactor leaving
    is_reactor = game.is_reactor(sid)
    
    # Check if this is the room creator (before becoming a player)
    is_creator_socket = (game.creator_sid == sid)
    
    was_creator_player = bool(player and player.player_id == game.creator_player_id)
    record_usage('player_left' if player else 'room_exited', game, player_id,
                 is_creator=was_creator_player or is_creator_socket, is_reactor=is_reactor,
                 player_count=len(game.players), flush=True)

    if player and player.waiting:
        game.remove_waiting_player(player)
        selfie_store.delete(player.selfie)
        player.selfie = None
        player.sid = None
        game_manager.unregister_player(player_id)
        game_manager.unregister_sid(sid)
        leave_room(room_code)
        emit('left_room')
        game.emit_waiting_list()
        return

    if player:
        selfie_store.delete(player.selfie)
        player.selfie = None
        # During an active round, leaving counts as dying. After the round ends,
        # remove the player so reset votes only wait on people still in the room.
        if game.game_running and not game.end_state and player.alive:
            player.left = True
            game.kill_player(player.player_id, death_cause='left_game')
            logger.info(f"Player {player.username} left during active game - marked as dead in room {room_code}")
        else:
            # Game not running or player already dead - remove them from the game
            if player in game.players:
                game.players.remove(player)
                if (player.pic not in game.backgrounds and
                        not any(other.pic == player.pic for other in game.players)):
                    game.backgrounds.append(player.pic)
            logger.info(f"Player {player.username} left room {room_code}")
        
        player.sid = None
        game_manager.unregister_player(player_id)

        if was_creator_player:
            reassign_room_creator(game, room_code, previous_host=player)
    
    if is_reactor:
        game.drop_reactor(sid, left=True)
        logger.info(f"Reactor left room {room_code} (screens still here: {len(game.reactor_sids)})")
    
    # Clean up sid mapping and leave the socket.io room
    game_manager.unregister_sid(sid)
    leave_room(room_code)
    
    # Notify the leaving client
    emit('left_room')
    
    # If no players left and no reactor, delete the room
    # OR if the creator left before opening the room
    should_delete = False
    if len(game.players) == 0 and not game.reactor_sid:
        should_delete = True
    elif is_creator_socket and not game.is_open:
        # Creator left during room setup
        should_delete = True
    
    if should_delete:
        # Notify any remaining clients
        socketio.emit('room_disbanded', {'message': 'Room has been closed'}, room=room_code)
        game_manager.remove_game(room_code, reason='host_left_setup' if is_creator_socket and not game.is_open else 'no_players')
        logger.info(f"Room {room_code} deleted")
    elif player:
        # Notify remaining players
        sendPlayerList(game, room_code)


# ============ TASK HANDLING ============

@socketio.on('add_task')
@room_event()
def addTask(data):
    """Add a task (should probably use API instead)."""
    player_id = data.get('player_id')
    game, player, room_code = get_game_and_player(player_id)
    
    if game:
        game.task_handler.add_task(data)
        print(data)


@socketio.on("complete_task")
@room_event()
def handleTaskComplete(data):
    game, player, room = get_game_and_player(data.get('player_id'))
    if not game or not player:
        return command_error('Game session not found.')
    request_id, assignment_id, round_id = (data.get(key) for key in ('request_id', 'assignment_id', 'round_id'))
    if not all(isinstance(value, str) and 0 < len(value) <= 128 for value in (request_id, assignment_id, round_id)):
        return command_error('Reload the page to restore the task command.', game, player, reason='invalid_task_command')
    if round_id != game.round_id:
        return command_error('This command belongs to an earlier round.', game, player, reason='stale_round')
    key = (player.player_id, request_id)
    cached = game.command_results.get(key)
    if cached:
        if cached['assignment_id'] != assignment_id:
            return command_error('The request ID belongs to another task.', game, player, reason='request_id_conflict')
        return copy.deepcopy(cached['response'])
    if not game.game_running or game.end_state or not player.alive or player.sus:
        return command_error('This player cannot complete a task now.', game, player, reason='inactive_task_player')
    if game.meeting or game.active_hack > 0 or game.active_meltdown:
        return command_error('Wait until the current event ends before you complete the task.', game, player, reason='task_blocked_by_event')
    with game.state_lock:
        where, index = player.find_assignment(assignment_id)
        if not where:
            return command_error('This task already changed. Use the current task.', game, player, reason='stale_assignment')
        finished_task = player.priority if where == 'priority' else player.hand[index]
        if game.denied_location and (finished_task.get('location') or '').lower() == game.denied_location.lower():
            return command_error('That area is blocked right now. Do another task.', game, player, reason='area_blocked')
        is_fake = bool(finished_task.get('is_fake'))
        is_priority = where == 'priority'
        if is_fake:
            game.stats['fake_tasks_completed'].append({'player_name': player.username, 'task_text': finished_task.get('task', '')})
            awards.note_prank_done(game, player, finished_task.get('task', ''))
            emit('fake_task_completed', {**metadata(game), 'task': finished_task.get('task'), 'location': finished_task.get('location')})
        else:
            previous = game.crew_score / game.taskGoal * 100 if game.taskGoal else 0
            game.crew_score += 1
            game.stats['tasks_completed'] += 1
            player.round_tasks_done += 1
            player.count_stat('tasks')
            if is_priority:
                player.swaps += 1
                game.stats['priority_tasks_completed'] = game.stats.get('priority_tasks_completed', 0) + 1
            game.emit_to_room('crew_score', {'score': game.crew_score})
            percentage = game.crew_score / game.taskGoal * 100 if game.taskGoal else 0
            for threshold in (20, 50, 80, 95):
                if previous < threshold <= percentage:
                    game.speaker.play_sound(f'{threshold}_percent_tasks')
                    break
            if percentage >= 100 and not game.intruders_revealed:
                game.on_tasks_complete(player)
                if game.meeting and game.meeting.trigger == 'tasks_complete':
                    record_usage('meeting_started', game, game.meeting.player_who_started_it.player_id, trigger='tasks_complete')
        player.last_task_location = finished_task.get('location')
        assigned_at = finished_task.get('assigned_monotonic')
        task_seconds = round(time.monotonic() - assigned_at, 1) if assigned_at is not None else None
        if task_seconds is not None and not is_fake:
            game.task_seconds.append(task_seconds)
        record_spectator(game, 'fake_done' if is_fake else 'task', player,
                         location=finished_task.get('location'))
        if player.selected_assignment == assignment_id:
            player.selected_assignment = None
        if is_priority:
            task_hand.end_priority(player, game, finished=True)
        else:
            task_hand.replace_in_hand(game, player, index)
        game.revision += 1
        task_hand.emit_hand(game, player)
    response = {'ok': True, 'request_id': request_id, 'state': room_state(game, player, request.sid)}
    game.command_results[key] = {'assignment_id': assignment_id, 'response': copy.deepcopy(response)}
    while len(game.command_results) > 256:
        game.command_results.popitem(last=False)
    record_usage('task_completed', game, player.player_id, is_fake=is_fake, is_priority=is_priority, crew_score=game.crew_score,
                 task_goal=game.taskGoal, task_seconds=task_seconds,
                 task_key=StatsTracker.task_key(finished_task), round_seconds=game.round_seconds())
    return response


@socketio.on("swap_task")
@room_event()
def handleSwapTask(data):
    """Trade one task in your hand for a new one. Swaps are earned by finishing Priority tasks."""
    game, player, room = get_game_and_player(data.get('player_id'))
    if not game or not player:
        return command_error('Game session not found.')
    if data.get('round_id') != game.round_id:
        return command_error('This command belongs to an earlier round.', game, player, reason='stale_round')
    with game.state_lock:
        if not game.game_running or game.end_state or not player.alive or player.sus:
            return command_error('This player cannot swap a task now.', game, player, reason='inactive_task_player')
        if game.meeting or game.active_hack > 0 or game.active_meltdown:
            return command_error('Wait until the current event ends before you swap.', game, player, reason='task_blocked_by_event')
        if player.swaps <= 0:
            return command_error('You have no swaps. Finish a Priority task to earn one.', game, player, reason='no_swaps')
        where, index = player.find_assignment(data.get('assignment_id'))
        if where != 'hand':
            return command_error('This task already changed. Use the current task.', game, player, reason='stale_assignment')
        if not task_hand.replace_in_hand(game, player, index):
            return command_error('No other task to swap in right now.', game, player, reason='no_tasks')
        player.swaps -= 1
        task_hand.count(game, 'swaps_used')
        game.revision += 1
        task_hand.emit_hand(game, player)
        record_usage('task_swapped', game, player.player_id, round_seconds=game.round_seconds())
        return {'ok': True, 'state': room_state(game, player, request.sid)}


@socketio.on("select_task")
@room_event()
def handleSelectTask(data):
    """The task a player tapped as the one they're doing (None to let go)."""
    game, player, room = get_game_and_player(data.get('player_id'))
    if not game or not player:
        return
    with game.state_lock:
        assignment_id = data.get('assignment_id')
        if assignment_id is None:
            player.selected_assignment = None
        elif player.find_assignment(assignment_id)[0]:
            player.selected_assignment = assignment_id


@socketio.on("clear_stolen")
@room_event()
def handleClearStolen(data):
    """An intruder puts away the tasks they stole (they also go at the next meeting)."""
    game, player, room = get_game_and_player(data.get('player_id'))
    if not game or not player:
        return command_error('Game session not found.')
    with game.state_lock:
        if player.stolen:
            player.stolen = None
            game.revision += 1
            task_hand.emit_hand(game, player)
        return {'ok': True}


# ============ CARD HANDLING ============

@socketio.on("play_card")
@room_event()
def playCard(data):
    """Handle card being played."""
    player_id = data.get('player_id')
    game, player, room_code = get_game_and_player(player_id)
    
    if not game or not player or not game.game_running or game.end_state or not player.alive or not player.sus or game.meeting:
        return command_error('This player cannot play a card now.')
    
    card = player.get_card(data.get('card_id'))
    if card:
        # Pass extra_data for cards that require additional input (e.g., Fake Task)
        extra_data = data.get('extra_data')
        had_meeting, had_meltdown = bool(game.meeting), bool(game.active_meltdown)
        accepted = card.play_card(player, extra_data)
        if accepted:
            player.count_stat('cards')
        record_usage('card_played' if accepted else 'card_rejected', game, player_id,
                     card_action=card.action, **({} if accepted else {'reason': 'effect_unavailable'}))
        if not had_meeting and game.meeting:
            player.count_stat('meetings')
            record_usage('meeting_started', game, player_id, trigger='card')
        if not had_meltdown and game.active_meltdown:
            record_usage('meltdown_started', game, player_id, trigger='card')
        print(data)
    else:
        record_usage('card_rejected', game, player_id, reason='card_not_in_hand')


# ============ MEETING HANDLING ============

def current_phase_player(data, stage=None):
    game, player, room = get_game_and_player(data.get('player_id'))
    if not game or not player or not game.game_running or game.end_state or not player.alive:
        return None, None
    if data.get('round_id') != game.round_id:
        return None, None
    if stage and (not game.meeting or game.meeting.stage != stage or data.get('meeting_id') != game.meeting.id):
        return None, None
    return game, player


@socketio.on("meeting")
@room_event()
def handleMeeting(data):
    game, player = current_phase_player(data)
    if game and player and player.sus:
        return command_error('Intruders can only call a meeting with a card.')
    # A double tap, or two people calling at once: the meeting they want is already open, so the
    # extra tap is not an error (an error box would cover the ready slide).
    if game and player and game.meeting and game.meeting.round_id == game.round_id:
        return {'ok': True, 'meeting_id': game.meeting.id}
    if not game or not game.start_meeting(player):
        return command_error('A meeting cannot start now.')
    player.count_stat('meetings')
    record_usage('meeting_started', game, player.player_id)
    return {'ok': True}


@socketio.on("ready")
@room_event()
def handleReady(data):
    game, player = current_phase_player(data, 'waiting')
    if not game:
        return command_error('This meeting is no longer in the ready phase.')
    player.ready = True
    sendPlayerList(game, game.room_code)
    game.try_start_voting()
    return {'ok': True}


@socketio.on("vote")
@room_event()
def handleVote(data):
    game, player = current_phase_player(data, 'voting')
    voted_for = game.getPlayerById(data.get('votedFor')) if game else None
    if not game or not voted_for or not voted_for.alive:
        return command_error('This vote is no longer valid.')
    game.meeting.register_vote(player, voted_for)
    return {'ok': True}


@socketio.on("veto")
@room_event()
def handleVeto(data):
    game, player = current_phase_player(data, 'voting')
    if not game:
        return command_error('This vote is no longer valid.')
    game.meeting.register_vote(player, veto=True)
    return {'ok': True}


@socketio.on('end_meeting')
@room_event()
def handleEndMeeting(data=None):
    game, player = current_phase_player(data or {})
    if not game or game.creator_sid != request.sid or not game.meeting or data.get('meeting_id') != game.meeting.id:
        return command_error('Only the host can end the current meeting.')
    game.meeting.end_meeting()
    return {'ok': True}


@socketio.on('host_start_voting')
@room_event()
def handleHostStartVoting(data=None):
    """Host only: open voting while some phones never slid ready (a big, chaotic room)."""
    data = data or {}
    game, player, room = get_game_and_player(data.get('player_id'))
    # Dead hosts keep the button: the host is often the first one killed.
    if not game or not player or game.creator_sid != request.sid or player.player_id != game.creator_player_id:
        return command_error('Only the host can start voting early.', game, player, reason='not_host')
    meeting = game.meeting
    if (not game.game_running or game.end_state or not meeting or meeting.stage != 'waiting'
            or data.get('round_id') != game.round_id or data.get('meeting_id') != meeting.id):
        return command_error('This meeting is no longer in the ready phase.', game, player, reason='stale_meeting')
    wait = meeting.host_override_in()
    if wait > 0:
        return command_error(f'Give everyone {wait} more seconds to get there.', game, player, reason='too_early')
    present = game.present_living_players()
    not_ready = sum(1 for p in present if not p.ready)
    if not game.host_start_voting():
        return command_error('Voting could not start.', game, player)
    record_usage('meeting_host_started_voting', game, player.player_id,
                 not_ready=not_ready, present=len(present))
    sendPlayerList(game, room)
    return {'ok': True}


# ============ MELTDOWN HANDLING ============

@socketio.on('meltdown')
@room_event()
def handleMeltdown(data=None):
    """Start a meltdown: SABOTAGE CORE on the big screen (or a phone, in older clients)."""
    sid = request.sid
    data = data if isinstance(data, dict) else {}
    game = None
    room_code = None
    player = None

    if data.get('player_id'):
        game, player, room_code = get_game_and_player(data.get('player_id'))
    if not game and data.get('room_code'):
        room_code = game_manager.resolve_room_code(data.get('room_code'))
        game = game_manager.get_game(room_code)
    if not game:
        game, room_code = game_manager.get_game_by_sid(sid)
    if not game:
        logger.warning(f"Meltdown failed - game not found for sid: {sid}")
        return command_error('The room is gone. Reload the big screen.', reason='room_removed')

    from_screen = game.is_reactor(sid)
    if not from_screen and not player:
        logger.warning(f"Meltdown rejected - unauthorized sid: {sid}")
        return command_error('This screen lost its place in the room. Reload it.', game, reason='not_reactor')
    if from_screen and game.reactor_sid != sid:
        game.add_reactor(sid)  # The screen someone is standing at is the reactor.
    if game.start_meltdown(trigger='reactor' if from_screen else 'phone'):
        record_usage('meltdown_started', game, player.player_id if player else None)
        logger.warning(f"Meltdown started in room {room_code} (triggered by sid: {sid})")
        return {'ok': True}
    if game.meeting:
        message = 'Not during a meeting.'
    elif game.active_meltdown:
        message = 'The core is already melting down.'
    elif not game.game_running or game.end_state:
        message = 'The round is over.'
    else:
        message = 'The sabotage did not start. Try again.'
    return command_error(message, game, player, reason='meltdown_refused')


@socketio.on("pin_entry")
@room_event()
def handlePinEntry(data):
    """Handle meltdown PIN entry."""
    player_id = data.get('player_id')
    pin = data.get('pin')
    room_code = game_manager.resolve_room_code(data.get('room_code')) if data.get('room_code') else None
    sid = request.sid
    
    logger.info(f"PIN entry attempt: player_id={player_id}, room_code={room_code}, pin={pin}")
    
    game = None
    
    # Try to find game by player_id first
    if player_id:
        game, player, room_code = get_game_and_player(player_id)
    
    # If not found, try by room_code
    if not game and room_code:
        game = game_manager.get_game(room_code)
    
    # Finally try by SID (for reactor)
    if not game:
        game, room_code = game_manager.get_game_by_sid(sid)
    
    if not game:
        logger.warning(f"PIN entry failed: game not found")
        return
    
    if not game.active_meltdown:
        logger.warning(f"PIN entry failed: no active meltdown in room {room_code}")
        return
    
    logger.info(f"Checking PIN {pin} in room {room_code}")
    game.check_pin(pin)
    logger.debug(f"PIN check complete")


# ============ PLAYER STATUS ============

@socketio.on('player_dead')
@room_event()
def handleDeath(data):
    """Handle player reporting their own death (I'm Dead button)."""
    game, player = current_phase_player(data)
    if not game:
        return command_error('This death report belongs to an inactive player or round.')
    # Intruders can't be killed. In prod room TREM (2026-11-03) an intruder tapped the meeting
    # screen's death button by mistake and handed the crew the round, so a stale phone can't either.
    if player.sus:
        return command_error("Intruders can't be killed.")
    meeting_id = data.get('meeting_id')
    if meeting_id and (not game.meeting or game.meeting.id != meeting_id):
        return command_error('This death report belongs to an earlier meeting.')
    current_task = player.get_task()
    task_name = current_task.get('task') if current_task else None
    game.kill_player(player.player_id, death_cause='murdered_during_task', task_name=task_name)
    return {'ok': True}


# ============ TASK LIST MANAGEMENT ============

@socketio.on('bind_account')
def handle_bind_account(data):
    """Sign in the socket that's already open, with a ticket from POST /api/account/ticket."""
    account_id = account_store.redeem_ticket(data.get('ticket') if isinstance(data, dict) else None)
    if not account_id or not account_store.get(account_id):
        return {'ok': False}
    account_by_sid[request.sid] = account_id
    game, _ = game_manager.get_game_by_sid(request.sid)
    if game:
        link_account(game.getPlayerBySid(request.sid), request.sid)
    return {'ok': True}


@socketio.on('unbind_account')
def handle_unbind_account(data=None):
    """After signing out: this socket goes back to the browser's own lists."""
    account_by_sid.pop(request.sid, None)
    game, _ = game_manager.get_game_by_sid(request.sid)
    if game:
        link_account(game.getPlayerBySid(request.sid), request.sid)
    return {'ok': True}


@socketio.on('get_my_task_lists')
def handle_get_my_task_lists(data):
    """Get all task lists created by the current player."""
    player_id = list_owner(data)
    if not player_id:
        emit('error', {'message': 'Player ID required'})
        return
    
    lists = task_list_manager.get_player_task_lists(player_id)
    starter_template = task_list_manager.get_default_task_list_template(data.get('lang'))
    emit('my_task_lists', {'lists': lists, 'starter_template': starter_template})


@socketio.on('load_task_list')
def handle_load_task_list(data):
    """Load a task list by its code."""
    code = task_list_manager.clean_code(data.get('code'))
    if not code:
        emit('error', {'message': 'Task list code required'})
        return
    
    task_list = task_list_manager.get_task_list(code)
    if not task_list:
        emit('error', {'message': f'Task list not found: {code}'})
        return
    
    emit('task_list_loaded', {'task_list': task_list})


@socketio.on('save_task_list_to_user')
def handle_save_task_list_to_user(data):
    """Save an external task list to the user's saved lists (without duplicating)."""
    player_id = list_owner(data)
    code = data.get('code', '').upper()
    
    if not player_id:
        emit('error', {'message': 'Player ID required'})
        return
    
    if not code:
        emit('error', {'message': 'Task list code required'})
        return
    
    success = task_list_manager.save_to_player_list(code, player_id)
    if success:
        lists = task_list_manager.get_player_task_lists(player_id)
        emit('my_task_lists', {'lists': lists})
        logger.info(f"Task list {code} saved to a host's lists")
    else:
        emit('error', {'message': f'Task list not found: {code}'})


@socketio.on('create_task_list')
def handle_create_task_list(data):
    """Create a new task list."""
    player_id = list_owner(data)
    name = data.get('name', 'My Task List')
    tasks = data.get('tasks', [])
    locations = data.get('locations')
    from_default = data.get('from_default', False)
    
    if not player_id:
        emit('error', {'message': 'Player ID required'})
        return
    
    if from_default:
        code = task_list_manager.import_from_default(player_id, name, data.get('lang'))
    else:
        # Validate locations before creating
        if not locations or len(locations) < 2:
            emit('error', {'message': 'At least 2 locations are required to create a task list'})
            return
        code = task_list_manager.create_task_list(player_id, name, tasks, locations)
    
    if code:
        task_list = task_list_manager.get_task_list(code)
        emit('task_list_created', {'task_list': task_list})
        logger.info(f"Task list created: {code}")
    else:
        emit('error', {'message': 'Failed to create task list'})


@socketio.on('update_task_list')
def handle_update_task_list(data):
    """Update a task list (name, tasks, or locations)."""
    player_id = list_owner(data)
    code = data.get('code', '').upper()
    updates = data.get('updates', {})
    
    if not code or not player_id:
        emit('error', {'message': 'Task list code required'})
        return
    
    success = task_list_manager.update_task_list(code, updates, player_id)
    if success:
        task_list = task_list_manager.get_task_list(code)
        emit('task_list_updated', {'task_list': task_list})
    else:
        emit('error', {'message': 'Failed to update task list. You may not be the owner.'})


@socketio.on('add_task_to_list')
def handle_add_task_to_list(data):
    """Add a single task to a task list."""
    player_id = list_owner(data)
    code = data.get('code', '').upper()
    task_obj = data.get('task')
    
    if not code or not task_obj or not player_id:
        emit('error', {'message': 'Code and task required'})
        return
    
    success = task_list_manager.add_task(code, task_obj, player_id)
    if success:
        task_list = task_list_manager.get_task_list(code)
        emit('task_list_updated', {'task_list': task_list})
    else:
        emit('error', {'message': 'Failed to add task'})


@socketio.on('remove_task_from_list')
def handle_remove_task_from_list(data):
    """Remove a task from a task list by index."""
    player_id = list_owner(data)
    code = data.get('code', '').upper()
    task_index = data.get('task_index')
    
    if not code or task_index is None or not player_id:
        emit('error', {'message': 'Code and task index required'})
        return
    
    success = task_list_manager.remove_task(code, task_index, player_id)
    if success:
        task_list = task_list_manager.get_task_list(code)
        emit('task_list_updated', {'task_list': task_list})
    else:
        emit('error', {'message': 'Failed to remove task'})


@socketio.on('delete_task_list')
def handle_delete_task_list(data):
    """Remove a task list from the player's saved lists (does not delete the file)."""
    player_id = list_owner(data)
    code = data.get('code', '').upper()
    
    if not player_id or not code:
        emit('error', {'message': 'Player ID and code required'})
        return
    
    # Only remove from player's list, don't delete the actual file
    success = task_list_manager.remove_from_player_list(code, player_id)
    if success:
        emit('task_list_deleted', {'code': code})
        logger.info(f"Task list {code} removed from a host's saved lists")
    else:
        emit('error', {'message': 'Task list not in your saved lists.'})


@socketio.on('star_task_list')
def handle_star_task_list(data):
    """Star or unstar one of the host's saved lists; starred lists sort to the top."""
    player_id = list_owner(data)
    code = data.get('code', '').upper() if isinstance(data.get('code'), str) else ''
    if not player_id or not code:
        emit('error', {'message': 'Player ID and code required'})
        return
    if task_list_manager.set_starred(code, player_id, bool(data.get('starred'))):
        emit('my_task_lists', {
            'lists': task_list_manager.get_player_task_lists(player_id),
            'starter_template': task_list_manager.get_default_task_list_template(data.get('lang')),
        })
    else:
        emit('error', {'message': 'Task list not in your saved lists.'})


@socketio.on('duplicate_task_list')
def handle_duplicate_task_list(data):
    """Duplicate a task list (for sharing/copying)."""
    player_id = list_owner(data)
    code = data.get('code', '').upper()
    new_name = data.get('new_name')
    
    if not player_id or not code:
        emit('error', {'message': 'Player ID and code required'})
        return
    
    new_code = task_list_manager.duplicate_task_list(code, player_id, new_name)
    if new_code:
        task_list = task_list_manager.get_task_list(new_code)
        emit('task_list_created', {'task_list': task_list})
        logger.info(f"Task list duplicated: {code} -> {new_code}")
    else:
        emit('error', {'message': 'Failed to duplicate task list'})


def saved_game_list_code(game):
    """A task list code that holds this room's tasks, made once per task set, or None for built-in tasks."""
    code = game.collaborative_task_list_code
    if code and task_list_manager.get_task_list(code):
        return code
    tasks = [{'task': task.get('task'), 'location': task.get('location')}
             for task in game.collaborative_tasks if isinstance(task, dict) and task.get('task')]
    if not tasks:
        return None
    fingerprint = hashlib.sha256(json.dumps(tasks, sort_keys=True).encode()).hexdigest()
    if getattr(game, 'saved_game_fingerprint', None) == fingerprint and task_list_manager.get_task_list(game.saved_game_code):
        return game.saved_game_code
    # The places the tasks use, topped up from the room's own when they use fewer than two.
    used = [task['location'] for task in tasks if task['location'] and task['location'] != 'Other']
    locations = list(dict.fromkeys(used if len(set(used)) >= 2 else used + [l for l in game.locations if l != 'Other']))
    now = time.gmtime()
    name = f"Game from {time.strftime('%b', now)} {now.tm_mday}"
    code = task_list_manager.create_task_list('saved_game', name, tasks, locations, source_template='saved_game')
    if code:
        game.saved_game_code, game.saved_game_fingerprint = code, fingerprint
    return code


@socketio.on('save_game_link')
@room_event(mutate=False)
def handle_save_game_link(data):
    """The end screen's "Save this game": a list code so any player can host these tasks later."""
    game, _, _ = get_game_and_player(data.get('player_id'))
    if not game:
        game, _ = game_manager.get_game_by_sid(request.sid)
    if not game:
        return command_error('Game session not found.')
    code = saved_game_list_code(game)
    # The game's token rides along so the saved link keeps the group (and its score) together.
    return {'ok': True, 'code': code, **({'task_count': len(game.collaborative_tasks), 'link_token': game.link_token}
                                         if code else {})}


TASK_LIST_VIA = ('preset', 'example', 'saved', 'saved_game', 'code', 'generator')


@socketio.on('apply_task_list_to_game')
@room_event()
def handle_apply_task_list_to_game(data):
    """Apply a saved task list to the current game."""
    room_code = game_manager.resolve_room_code(data.get('room_code'))
    task_list_code = task_list_manager.clean_code(data.get('task_list_code'))
    sid = request.sid
    
    game = game_manager.get_game(room_code)
    if not game:
        emit('error', {'message': 'Game not found'})
        return
    
    if game.creator_sid != sid:
        emit('error', {'message': 'Only the room creator can change task settings'})
        return
    
    if game.game_running:
        emit('error', {'message': 'Cannot change tasks while game is running'})
        return
    
    task_list = task_list_manager.get_task_list(task_list_code)
    if not task_list:
        emit('error', {'message': f'Task list not found: {task_list_code}'})
        return
    
    # Update game locations and reload task handler with the task list's tasks
    game.locations = task_list['locations'].copy()
    if 'Other' not in game.locations:
        game.locations.append('Other')
    
    # Override the task handler with the loaded tasks
    game.task_handler.locations = game.locations
    game.task_handler.tasks = [task.copy() for task in task_list['tasks']]
    game.task_list_applied = True  # Mark that a task list was explicitly applied
    # How the host picked it, for the round stats (see docs/gameplay-metrics.md).
    picked_via = data.get('picked_via')
    game.task_list_via = picked_via if picked_via in TASK_LIST_VIA else 'saved'
    game.clear_task_writing()
    
    # Also populate collaborative tasks so they show in the task editor
    game.collaborative_tasks = [dict(task, task_id=str(uuid4())) for task in task_list['tasks']]
    game.collaborative_task_list_code = task_list_code  # Track the code
    game.collaborative_task_list_name = task_list['name']  # Track the name
    
    # Rebuild card deck with new locations
    from assets.card import CardDeck
    game.card_deck = CardDeck(game.locations, game.socket, game)
    
    logger.info(f"Applied task list {task_list_code} to game {room_code}: {len(task_list['tasks'])} tasks loaded, task_list_applied={game.task_list_applied}")
    logger.info(f"Task handler now has {len(game.task_handler.tasks)} tasks")
    emit('task_list_applied', {
        'task_list_code': task_list_code,
        'task_list_name': task_list['name'],
        'task_count': len(task_list['tasks']),
        'locations': game.locations
    })
    # Also send updated config
    emit('game_config', game.get_config())
    
    # Broadcast locations to all players in the room so they have the updated locations
    socketio.emit('task_locations', game.locations, room=room_code)


# ============ COLLABORATIVE TASK CREATION ============

@socketio.on('toggle_task_creation_mode')
@room_event()
def handle_toggle_task_creation_mode(data):
    """Toggle task creation mode on/off from the lobby - only affects requesting client."""
    room_code = game_manager.resolve_room_code(data.get('room_code'))
    enable = data.get('enable', True)
    
    game = game_manager.get_game(room_code)
    if not game:
        emit('error', {'message': 'Game not found'})
        return
    
    if game.game_running:
        emit('error', {'message': 'Cannot toggle task creation during game'})
        return
    
    # Set task creation mode on the game (needed for task operations to work)
    game.task_creation_mode = enable
    
    if enable:
        # Only send to the requesting client, not the whole room
        min_tasks = get_min_tasks_needed(game)
        emit('enter_task_creation', {
            'min_tasks': min_tasks,
            'current_tasks': len(game.collaborative_tasks),
            'tasks': game.collaborative_tasks,
            'locations': game.locations,
            'task_list_code': game.collaborative_task_list_code
        })
        logger.info(f"Task creation mode enabled for client in room {room_code}")
    else:
        emit('exit_task_creation')
        logger.info(f"Task creation mode disabled for client in room {room_code}")


@socketio.on('get_collaborative_tasks')
@room_event(mutate=False)
def handle_get_collaborative_tasks(data):
    """Get current collaborative tasks for a room."""
    room_code = game_manager.resolve_room_code(data.get('room_code'))
    device_id = list_owner(data, 'device_id')  # To check ownership
    
    game = game_manager.get_game(room_code)
    if not game:
        emit('error', {'message': 'Game not found'})
        return
    
    # Check if user owns the current task list
    is_owner = True  # Default to true for new/empty lists
    if game.collaborative_task_list_code and device_id:
        task_list = task_list_manager.get_task_list(game.collaborative_task_list_code)
        if task_list:
            stored_creator = task_list.get('creator_id')
            is_owner = (stored_creator == device_id)
            logger.info(f"Ownership check for {game.collaborative_task_list_code}: is_owner={is_owner}")
    elif game.collaborative_task_list_code and not device_id:
        # No device_id provided - can't determine ownership
        is_owner = False
        logger.warning(f"No device_id provided for ownership check of {game.collaborative_task_list_code}")
    
    min_tasks = get_min_tasks_needed(game)
    emit('collaborative_tasks', {
        'tasks': game.collaborative_tasks,
        'min_tasks': min_tasks,
        'task_list_code': game.collaborative_task_list_code,
        'task_list_name': game.collaborative_task_list_name,
        'collaborative_mode': game.collaborative_mode,
        'is_owner': is_owner
    })


@socketio.on('add_example_tasks')
@room_event()
def handle_add_example_tasks(data):
    """Host only: a lobby short on tasks adds the example list in one tap.

    Big lobbies stalled on Halloween 2026 because 14 people had to write 42 tasks before
    Start worked. Tasks the room already wrote are kept; the example's are added after them.
    """
    game, player, room = get_game_and_player(data.get('player_id')) if data.get('player_id') else (None, None, None)
    game = game or game_manager.get_game(game_manager.resolve_room_code(data.get('room_code')))
    if not game:
        return command_error('Game not found.')
    if request.sid != game.creator_sid:
        return command_error('Only the host can add the example list.', game, player, reason='not_host')
    if game.game_running:
        return command_error('Cannot change tasks while the game is running.', game, player, reason='round_running')
    tasks, example_locations = task_list_manager.example_tasks(data.get('lang'))
    if not tasks:
        return command_error('The example list is missing.', game, player, reason='no_example_list')

    had = len(game.collaborative_tasks)
    # Keep the locations the room's own tasks use; drop unused defaults the host never filled.
    used = []
    for task in game.collaborative_tasks:
        location = task.get('location') or 'Other'
        if location != 'Other' and location not in used:
            used.append(location)
    game.locations = used + [loc for loc in example_locations if loc not in used and loc != 'Other'] + ['Other']
    game.task_handler.locations = game.locations
    game.collaborative_tasks = game.collaborative_tasks + [dict(task, task_id=str(uuid4())) for task in tasks]
    game.task_handler.tasks = [task.copy() for task in game.collaborative_tasks]
    game.task_list_applied = True
    # Without this the round reads as a saved list the host brought along.
    game.task_list_via = game.task_list_via or 'example'
    if not had:
        game.collaborative_task_list_code = None
        game.collaborative_task_list_name = task_list_manager.get_default_task_list_template(data.get('lang'))['name']
    from assets.card import CardDeck
    game.card_deck = CardDeck(game.locations, game.socket, game)
    record_usage('example_tasks_added', game, player.player_id if player else None,
                 tasks_before=had, tasks_after=len(game.collaborative_tasks), players=len(game.players))
    socketio.emit('task_locations', game.locations, room=game.room_code)
    return {'ok': True, 'task_count': len(game.collaborative_tasks)}


@socketio.on('toggle_collaborative_mode')
@room_event()
def handle_toggle_collaborative_mode(data):
    """Toggle whether all players can add tasks or just the host."""
    room_code = game_manager.resolve_room_code(data.get('room_code'))
    enabled = data.get('enabled', False)
    sid = request.sid
    
    game = game_manager.get_game(room_code)
    if not game:
        emit('error', {'message': 'Game not found'})
        return
    
    # Only host can toggle collaborative mode
    if game.creator_sid != sid:
        emit('error', {'message': 'Only the host can change this setting'})
        return
    
    game.collaborative_mode = enabled
    
    # Broadcast the change to all players
    socketio.emit('collaborative_mode_changed', {
        'enabled': enabled
    }, room=room_code)
    
    logger.info(f"Collaborative mode {'enabled' if enabled else 'disabled'} in room {room_code}")


@socketio.on('add_collaborative_task')
@room_event()
def handle_add_collaborative_task(data):
    """Add a task during collaborative creation phase."""
    room_code = game_manager.resolve_room_code(data.get('room_code'))
    task = data.get('task', {})
    sid = request.sid
    
    game = game_manager.get_game(room_code)
    if not game:
        emit('error', {'message': 'Game not found'})
        return
    
    # Allow task addition when room is open and game hasn't started
    if game.game_running:
        emit('error', {'message': 'Cannot add tasks while game is running'})
        return
    
    if not game.is_open:
        emit('error', {'message': 'Room is not open yet'})
        return
    
    # Check permissions: only host can add tasks unless collaborative_mode is enabled
    is_host = (game.creator_sid == sid)
    if not is_host and not game.collaborative_mode:
        emit('error', {'message': 'Only the host can add tasks. Ask them to enable collaborative mode.'})
        return
    
    # Validate task
    if not task.get('task'):
        emit('error', {'message': 'Task description required'})
        return
    
    # Set defaults
    task.setdefault('location', 'Other')
    task.pop('difficulty', None)
    task['task_id'] = str(uuid4())
    
    # Add to collaborative tasks
    game.collaborative_tasks.append(task)
    writer = game.getPlayerBySid(sid)
    # The host counts as one writer whether or not their player exists yet.
    game.note_task_written('host' if is_host else writer.player_id if writer else sid, is_host)
    
    # Broadcast to all players in the room
    min_tasks = get_min_tasks_needed(game)
    socketio.emit('collaborative_task_added', {
        'task': task,
        'total_tasks': len(game.collaborative_tasks),
        'min_tasks': min_tasks
    }, room=room_code)
    
    logger.info(f"Collaborative task added in room {room_code}: {task.get('task')[:50]}")


@socketio.on('remove_collaborative_task')
@room_event()
def handle_remove_collaborative_task(data):
    """Remove a task during collaborative creation phase."""
    room_code = game_manager.resolve_room_code(data.get('room_code'))
    task_index = data.get('task_index')
    
    game = game_manager.get_game(room_code)
    if not game:
        emit('error', {'message': 'Game not found'})
        return
    
    # Allow task removal when room is open and game hasn't started
    if game.game_running:
        emit('error', {'message': 'Cannot remove tasks while game is running'})
        return
    
    if not game.is_open:
        emit('error', {'message': 'Room is not open yet'})
        return

    if request.sid != game.creator_sid and not game.collaborative_mode:
        return command_error('Only the host can remove tasks.')

    if data.get('task_id'):
        task_index = next((index for index, task in enumerate(game.collaborative_tasks)
                           if task.get('task_id') == data['task_id']), None)
    
    if not isinstance(task_index, int) or task_index < 0 or task_index >= len(game.collaborative_tasks):
        emit('error', {'message': 'Invalid task index'})
        return
    
    removed_task = game.collaborative_tasks.pop(task_index)
    
    # Broadcast to all players in the room
    socketio.emit('collaborative_task_removed', {
        'index': task_index,
        'total_tasks': len(game.collaborative_tasks)
    }, room=room_code)
    
    logger.info(f"Collaborative task removed in room {room_code}: {removed_task.get('task', '')[:50]}")


@socketio.on('update_game_locations')
@room_event()
def handle_update_game_locations(data):
    """Update game locations during task creation mode. Only the host can do this."""
    room_code = game_manager.resolve_room_code(data.get('room_code'))
    locations = data.get('locations', [])
    sid = request.sid
    
    game = game_manager.get_game(room_code)
    if not game:
        emit('error', {'message': 'Game not found'})
        return
    
    # Only host can edit locations
    if game.creator_sid != sid:
        emit('error', {'message': 'Only the host can edit locations'})
        return
    
    if game.game_running:
        emit('error', {'message': 'Cannot change locations while game is running'})
        return
    
    # Ensure 'Other' is always included
    if 'Other' not in locations:
        locations.append('Other')
    
    game.locations = locations
    game.task_handler.locations = locations
    
    # Rebuild card deck with new locations
    from assets.card import CardDeck
    game.card_deck = CardDeck(game.locations, game.socket, game)
    
    # Broadcast updated locations to all players in the room
    socketio.emit('task_locations', locations, room=room_code)
    logger.info(f"Updated locations in room {room_code}: {locations}")


@socketio.on('finalize_collaborative_tasks')
@room_event()
def handle_finalize_collaborative_tasks(data):
    game = game_manager.get_game(game_manager.resolve_room_code(data.get('room_code')))
    if not game:
        return command_error('Game not found.')
    return start_room(game, test_mode=data.get('test_mode'))


@socketio.on('save_collaborative_tasks')
@room_event()
def handle_save_collaborative_tasks(data):
    """Save the current collaborative tasks as a new or updated task list."""
    room_code = game_manager.resolve_room_code(data.get('room_code'))
    name = data.get('name', 'Collaborative Task List')
    device_id = list_owner(data, 'device_id')  # The account when signed in, else this browser's device_id
    force_new = data.get('force_new', False)  # Explicitly create a new list
    
    logger.info(f"save_collaborative_tasks called: room={room_code}, force_new={force_new}")
    
    game = game_manager.get_game(room_code)
    if not game:
        emit('error', {'message': 'Game not found'})
        return
    
    logger.info(f"Game found, collaborative_task_list_code={game.collaborative_task_list_code}, num_tasks={len(game.collaborative_tasks)}")
    
    if len(game.collaborative_tasks) == 0:
        emit('error', {'message': 'No tasks to save'})
        return
    
    if not device_id:
        emit('error', {'message': 'Device ID required to save task list'})
        return
    
    # If we already have a code for this session and NOT forcing a new list
    if game.collaborative_task_list_code and not force_new:
        # Check ownership first before attempting update
        existing_list = task_list_manager.get_task_list(game.collaborative_task_list_code)
        if existing_list:
            stored_creator = existing_list.get('creator_id')
            logger.info(f"Existing list found: owner_match={stored_creator == device_id}")
            
            if stored_creator == device_id:
                # We own it - update it
                success = task_list_manager.update_task_list(
                    game.collaborative_task_list_code,
                    {
                        'name': name,
                        'tasks': game.collaborative_tasks,
                        'locations': game.locations
                    },
                    device_id
                )
                if success:
                    game.collaborative_task_list_name = name  # Update stored name
                    socketio.emit('collaborative_tasks_saved', {
                        'code': game.collaborative_task_list_code,
                        'name': name,
                        'task_count': len(game.collaborative_tasks),
                        'updated': True,
                        'is_owner': True
                    }, room=room_code)
                    logger.info(f"Updated collaborative task list {game.collaborative_task_list_code} in room {room_code}")
                    return
        
        # We don't own this list - notify client but don't auto-create a copy
        # Client must explicitly request a new list with force_new=True
        socketio.emit('collaborative_tasks_saved', {
            'code': game.collaborative_task_list_code,
            'name': game.collaborative_task_list_name or name,
            'task_count': len(game.collaborative_tasks),
            'updated': False,
            'is_owner': False,
            'message': 'You do not own this task list. Use "Save As New" to create your own copy.'
        }, room=room_code)
        logger.info(f"Skipped auto-save for non-owned task list {game.collaborative_task_list_code} in room {room_code}")
        return
    
    # Create new task list (either no existing code, or force_new requested)
    code = task_list_manager.create_task_list(
        device_id, 
        name, 
        game.collaborative_tasks, 
        game.locations
    )
    if code:
        game.collaborative_task_list_code = code
        game.collaborative_task_list_name = name  # Store the name
        socketio.emit('collaborative_tasks_saved', {
            'code': code,
            'name': name,
            'task_count': len(game.collaborative_tasks),
            'updated': False,
            'is_owner': True
        }, room=room_code)
        # Only a tap on Save or Save As New gets here; the auto-save updates an existing list above.
        game.task_list_saved = True
        record_usage('task_list_saved', game, how='lobby_copy' if force_new else 'lobby',
                     task_count=len(game.collaborative_tasks))
        logger.info(f"Created collaborative task list {code} in room {room_code}")
    else:
        emit('error', {'message': 'Failed to save task list'})


# ============ STARTUP ============

if __name__ == '__main__':
    local_ip = get_local_ip()
    logger.info("Starting server...")
    
    # Check for development mode (disable SSL)
    dev_mode = os.environ.get('DEV', '').lower() in ('1', 'true', 'yes')
    
    # Check if SSL certificates exist
    cert_file = os.path.join(os.path.dirname(__file__), 'cert.pem')
    key_file = os.path.join(os.path.dirname(__file__), 'key.pem')
    
    use_ssl = os.path.exists(cert_file) and os.path.exists(key_file) and not dev_mode
    
    if dev_mode:
        logger.info(" * DEV MODE: SSL disabled")
    
    if use_ssl:
        logger.info(f" * Running with HTTPS at: https://{local_ip}:5001")
        logger.info(" * Note: You may need to accept the self-signed certificate in your browser")
        socketio.run(app, host='0.0.0.0', port=5001, debug=False, 
                     certfile=cert_file, keyfile=key_file)
    else:
        logger.info(f" * Running with HTTP at: http://{local_ip}:5001")
        if not dev_mode:
            logger.info(" * For HTTPS, generate certificates with:")
            logger.info("   openssl req -x509 -newkey rsa:4096 -nodes -out cert.pem -keyout key.pem -days 365")
        socketio.run(app, host='0.0.0.0', port=5001, debug=False)
