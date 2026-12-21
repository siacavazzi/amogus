import { cardCopy, cardMessage, cardName, listCardNames, parseCards } from '../../utils/cardCopy';

describe('cardCopy', () => {
    it('names Self Report as an emergency meeting', () => {
        expect(cardName('Self Report')).toBe('Emergency Meeting');
    });

    it('fills in the card numbers', () => {
        expect(cardCopy({ action: 'EMP', duration: 60 }).does).toMatch(/60s/);
        expect(cardCopy({ action: 'Area Denial', location: 'Kitchen', duration: 120 }).does).toBe("Lock Kitchen for 2 min: its tasks can't be done.");
        expect(cardCopy({ action: 'Shorten Meltdown', duration: 12 }).does).toMatch(/12s less/);
    });

    it("falls back to the server's text for a card it doesn't know", () => {
        expect(cardCopy({ action: 'Discard and Draw', text: 'Swap a card' })).toEqual({ name: 'Discard and Draw', does: 'Swap a card', when: '' });
    });

    it('lists a hand in words', () => {
        expect(listCardNames([{ action: 'Fake Task' }])).toBe('Fake Task');
        expect(listCardNames([{ action: 'Fake Task' }, { action: 'EMP' }, { action: 'Self Report' }])).toBe('Fake Task, EMP and Emergency Meeting');
    });

    it('names cards in pop-ups by the name on the card', () => {
        expect(cardMessage({ kind: 'card_drawn', card: 'Self Report', message: 'You drew Self Report' })).toBe('You drew Emergency Meeting');
        expect(cardMessage({ kind: 'card_played', card: 'Self Report', name: 'Ana' })).toBe('Ana played Emergency Meeting');
        expect(cardMessage({ kind: 'something_new', card: 'EMP', message: 'Hi' })).toBe('Hi');
    });

    it('reads cards sent as JSON and skips broken ones', () => {
        expect(parseCards(['{"action":"EMP"}', 'nope', { action: 'Fake Task' }])).toEqual([{ action: 'EMP' }, { action: 'Fake Task' }]);
    });
});
