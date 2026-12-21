"""Who becomes an intruder: random, but shuffled like a music playlist rather than a dice roll.

Pure chance lets the same person be intruder three rounds running while someone else never
gets a turn, and players read that as the game being rigged. So the room keeps a tally per
player of two numbers:

  times  - rounds this player was dealt intruder
  share  - their fair share: the chance they had of being intruder in each round they played
           (1 of 6 players with 1 intruder adds 1/6 a round)

A player's "lead" is times minus share: above zero they have had more than their fair share,
below zero they are owed a turn. Each whole round of lead over the most-owed player in the
room cuts their odds to a quarter (LEAD_PENALTY). Nobody's odds ever reach zero, so anyone can
still be dealt intruder, two rounds running included; it just gets less likely.

With 6 players and one intruder, the player who was just intruder is dealt it again about
1 time in 20 instead of 1 in 6. Over 12 rounds nearly every player gets a turn; by pure chance
someone was still waiting in more than half of such groups. (Prod, Oct-Nov 2026: one room of 5
had one player intruder 5 times in 9 rounds while 2 others never were.)

The tally lives on the room, keyed by the in-room player id, so it survives Play Again and a
phone rejoining with its saved id. It is never written to disk or a log and goes with the room.
"""
import random

# How much each round of being "ahead" of the others cuts a player's odds: 4 = to a quarter.
# 1 would be pure chance. Higher evens turns out faster but makes the pick easier to guess
# ("Sam was intruder last time, so it's not Sam").
LEAD_PENALTY = 4

# Caps the exponent so a long session can't push anyone's odds to effectively zero
MAX_LEAD = 4


def _entry(tally, player_id):
    return tally.setdefault(player_id, {'times': 0, 'share': 0.0})


def lead(tally, player_id):
    """Rounds as intruder beyond this player's fair share (negative: they are owed a turn)."""
    entry = tally.get(player_id)
    return entry['times'] - entry['share'] if entry else 0.0


def weights(tally, players):
    """Relative odds for each player, the most-owed player at 1."""
    leads = [lead(tally, player.player_id) for player in players]
    lowest = min(leads, default=0)
    return [LEAD_PENALTY ** -min(value - lowest, MAX_LEAD) for value in leads]


def pick(players, count, tally, rng=None):
    """Choose `count` intruders from `players`, one at a time, weighted by the tally."""
    rng = rng or random
    pool = list(players)
    chosen = []
    for _ in range(min(count, len(pool))):
        choice = rng.choices(pool, weights(tally, pool))[0]
        chosen.append(choice)
        pool.remove(choice)
    return chosen


def record_round(tally, players, intruders):
    """Add a dealt round to the tally: everyone's fair share, and a turn for each intruder."""
    if not players:
        return
    share = len(intruders) / len(players)
    for player in players:
        _entry(tally, player.player_id)['share'] += share
    for player in intruders:
        _entry(tally, player.player_id)['times'] += 1


def record_late_join(tally, player, odds, is_intruder):
    """A phone dealt into a running round: its chance then was `odds`."""
    entry = _entry(tally, player.player_id)
    entry['share'] += odds
    if is_intruder:
        entry['times'] += 1
