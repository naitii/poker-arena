"""Cards, seeded shuffling and hand evaluation.

A card is a two-character string: rank in "23456789TJQKA", suit in "cdhs".
"""

import hashlib
import hmac
from collections import Counter
from itertools import combinations

RANKS = "23456789TJQKA"
SUITS = "cdhs"
DECK = tuple(r + s for r in RANKS for s in SUITS)

HIGH_CARD, PAIR, TWO_PAIR, TRIPS, STRAIGHT, FLUSH, FULL_HOUSE, QUADS, STRAIGHT_FLUSH = range(9)
CATEGORY_NAMES = (
    "high_card", "pair", "two_pair", "three_of_a_kind", "straight",
    "flush", "full_house", "four_of_a_kind", "straight_flush",
)


def shuffled_deck(seed: bytes) -> list[str]:
    """Deterministic Fisher-Yates driven by HMAC-SHA256(seed, counter)."""
    deck = list(DECK)
    counter = 0
    for i in range(len(deck) - 1, 0, -1):
        n = i + 1
        limit = (1 << 64) - ((1 << 64) % n)  # rejection sampling: no modulo bias
        while True:
            block = hmac.new(seed, counter.to_bytes(8, "big"), hashlib.sha256).digest()
            counter += 1
            value = int.from_bytes(block[:8], "big")
            if value < limit:
                break
        j = value % n
        deck[i], deck[j] = deck[j], deck[i]
    return deck


def _score5(cards: tuple[str, ...]) -> tuple[int, ...]:
    ranks = sorted((RANKS.index(c[0]) for c in cards), reverse=True)
    flush = len({c[1] for c in cards}) == 1
    # Ranks ordered by (multiplicity, rank), which is the tie-break order.
    groups = sorted(Counter(ranks).items(), key=lambda kv: (kv[1], kv[0]), reverse=True)
    ordered = tuple(r for r, _ in groups)
    shape = tuple(n for _, n in groups)

    straight_high = None
    if len(groups) == 5:
        if ranks[0] - ranks[4] == 4:
            straight_high = ranks[0]
        elif ranks == [12, 3, 2, 1, 0]:  # wheel: A-2-3-4-5
            straight_high = 3

    if straight_high is not None and flush:
        return (STRAIGHT_FLUSH, straight_high)
    if shape == (4, 1):
        return (QUADS, *ordered)
    if shape == (3, 2):
        return (FULL_HOUSE, *ordered)
    if flush:
        return (FLUSH, *ranks)
    if straight_high is not None:
        return (STRAIGHT, straight_high)
    if shape == (3, 1, 1):
        return (TRIPS, *ordered)
    if shape == (2, 2, 1):
        return (TWO_PAIR, *ordered)
    if shape == (2, 1, 1, 1):
        return (PAIR, *ordered)
    return (HIGH_CARD, *ranks)


def best_hand(cards: list[str]) -> tuple[tuple[int, ...], list[str]]:
    """Best five-card hand out of 5-7 cards: (comparable score, the five cards)."""
    best = max(combinations(cards, 5), key=_score5)
    return _score5(best), list(best)
