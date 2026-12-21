// This phone's own note of when it last played, so stats can count returning players without an ID.
// The note stays on the phone. When a round starts, the phone tells the server only: new or
// returning, whole days since the last game, and whether it has hosted before. Nothing in that
// lets the server tell which phone it is.

export const PLAY_HISTORY_KEY = 'sp_play_history';
const LAST_GAME_KEY = 'sus_last_game_v1'; // utils/lastGame.js: phones that played before this shipped
const DAY_MS = 24 * 60 * 60 * 1000;
// Rounds closer together than this are one visit, so a party that runs past midnight counts once.
export const VISIT_GAP_MS = 8 * 60 * 60 * 1000;
const MAX_DAYS = 90;

const isTime = value => typeof value === 'number' && Number.isFinite(value) && value > 0;

function parse(storage, key) {
    try { return JSON.parse(storage.getItem(key)) || null; } catch (error) {
        if (error instanceof SyntaxError) return null; // A damaged note starts over.
        throw error;
    }
}

/**
 * What to report for a round starting now, and the note to keep once the server has it.
 * `report` is null when this room was already reported during this visit.
 */
export function planVisit({ roomCode, isHost, now = Date.now(), storage } = {}) {
    let saved;
    let lastGame = null;
    try {
        const store = storage || window.localStorage;
        saved = parse(store, PLAY_HISTORY_KEY);
        if (!isTime(saved?.last)) {
            saved = null;
            lastGame = parse(store, LAST_GAME_KEY);
        }
    } catch (_) {
        return { report: { status: 'unknown', new_visit: true, days_since_last: null, hosting: isHost ? 'unknown' : 'no' }, note: null };
    }
    const last = saved ? saved.last : isTime(lastGame?.playedAt) ? lastGame.playedAt : null;
    const sameVisit = !!saved && Math.abs(now - saved.last) < VISIT_GAP_MS;
    // The last game before this visit; null means this visit is the phone's first.
    const before = sameVisit ? (isTime(saved.before) ? saved.before : null) : last;
    const hosted = saved?.hosted === true;
    const note = {
        last: now, before, hosted: hosted || !!isHost,
        room: roomCode,
    };
    if (sameVisit && saved.room === roomCode) return { report: null, note };
    return {
        report: {
            status: before ? 'returning' : 'new',
            new_visit: !sameVisit,
            days_since_last: before ? Math.min(MAX_DAYS, Math.max(0, Math.round((now - before) / DAY_MS))) : null,
            hosting: !isHost ? 'no' : hosted ? 'again' : 'first',
        },
        note,
    };
}

export function keepNote(note, storage) {
    if (!note) return;
    try { (storage || window.localStorage).setItem(PLAY_HISTORY_KEY, JSON.stringify(note)); } catch (_) { /* Storage can be unavailable. */ }
}

/** Report a started round. The note is kept only once the server counted it (not a practice game). */
export function reportRound(socket, { roomCode, isHost }) {
    try {
        if (!socket?.connected || !roomCode) return;
        const { report, note } = planVisit({ roomCode, isHost });
        if (!report) { keepNote(note); return; }
        socket.emit('phone_played', report, response => { if (response?.ok) keepNote(note); });
    } catch (_) { /* Metrics never get in the way of play. */ }
}
