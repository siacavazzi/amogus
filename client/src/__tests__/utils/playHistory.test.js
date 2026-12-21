import { PLAY_HISTORY_KEY, keepNote, planVisit } from '../../utils/playHistory';

const HOUR = 3600 * 1000;
const DAY = 24 * HOUR;
const NOW = Date.UTC(2026, 11, 21, 22);

function memoryStorage(initial = {}) {
    const values = { ...initial };
    return { values, getItem: key => values[key] ?? null, setItem: (key, value) => { values[key] = value; } };
}

function play(storage, roomCode, now, isHost = false) {
    const { report, note } = planVisit({ roomCode, isHost, now, storage });
    keepNote(note, storage);
    return report;
}

describe('play history', () => {
    test('a first game is new, and the next rounds in that room say nothing', () => {
        const storage = memoryStorage();
        expect(play(storage, 'ABCD', NOW)).toEqual({ status: 'new', new_visit: true, days_since_last: null, hosting: 'no' });
        expect(play(storage, 'ABCD', NOW + HOUR)).toBeNull();
    });

    test('a second room on the same night is still a new phone, and not a new visit', () => {
        const storage = memoryStorage();
        play(storage, 'ABCD', NOW);
        expect(play(storage, 'EFGH', NOW + 3 * HOUR, true)).toEqual({ status: 'new', new_visit: false, days_since_last: null, hosting: 'first' });
    });

    test('coming back another day is returning, for every room that night', () => {
        const storage = memoryStorage();
        play(storage, 'ABCD', NOW, true);
        expect(play(storage, 'EFGH', NOW + 6 * DAY, true)).toEqual({ status: 'returning', new_visit: true, days_since_last: 6, hosting: 'again' });
        expect(play(storage, 'JKLM', NOW + 6 * DAY + HOUR)).toEqual({ status: 'returning', new_visit: false, days_since_last: 6, hosting: 'no' });
    });

    test('a phone that finished a game before this shipped is returning', () => {
        const storage = memoryStorage({ sus_last_game_v1: JSON.stringify({ code: 'ABC123', playedAt: NOW - 10 * DAY }) });
        expect(play(storage, 'ABCD', NOW)).toMatchObject({ status: 'returning', days_since_last: 10 });
    });

    test('the report never carries the room code, a time or an ID', () => {
        const report = play(memoryStorage(), 'ABCD', NOW);
        expect(Object.keys(report).sort()).toEqual(['days_since_last', 'hosting', 'new_visit', 'status']);
    });

    test('a damaged note starts over; blocked storage says unknown', () => {
        expect(play(memoryStorage({ [PLAY_HISTORY_KEY]: '{oops' }), 'ABCD', NOW).status).toBe('new');
        const blocked = { getItem() { throw new Error('SecurityError'); }, setItem() { throw new Error('SecurityError'); } };
        expect(play(blocked, 'ABCD', NOW).status).toBe('unknown');
    });
});
