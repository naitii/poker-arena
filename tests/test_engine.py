import random

import pytest

from poker_arena.engine.cards import DECK, best_hand, shuffled_deck
from poker_arena.engine.holdem import Hand, IllegalAction, next_blinds


def make(stacks, *, variant="nl", sb=5, bb=10, deck=None, prev_bb=None):
    seats = list(range(len(stacks)))
    button, sb_seat, bb_seat = next_blinds(seats, prev_bb)
    hand = Hand(
        variant=variant,
        sb=sb,
        bb=bb,
        players=[(i, f"p{i}", s) for i, s in enumerate(stacks)],
        button=button,
        sb_seat=sb_seat,
        bb_seat=bb_seat,
        deck=deck or shuffled_deck(b"fixed"),
    )
    return hand, hand.start()


def rigged(holes_in_deal_order, board):
    """A deck dealing those hole cards (first = left of button) and that board."""
    top = [h[0] for h in holes_in_deal_order] + [h[1] for h in holes_in_deal_order]
    rest = [c for c in DECK if c not in top and c not in board]
    runout = [rest.pop(), *board[:3], rest.pop(), board[3], rest.pop(), board[4]]
    return top + runout + rest


def legal(hand):
    return {a["action"]: a for a in hand.legal_actions()}


def of_type(events, kind):
    return next(e for e in events if e["type"] == kind)


# ---- cards ---------------------------------------------------------------


@pytest.mark.parametrize(
    "stronger, weaker",
    [
        ("As Ks Qs Js Ts", "9s 9h 9d 9c As"),
        ("9s 9h 9d 9c 2s", "As Ah Ad Kc Ks"),
        ("2s 2h 2d 3c 3s", "As Ks Qs Js 9s"),
        ("2s 4s 6s 8s Ts", "As Kh Qd Jc Ts"),
        ("2s 3h 4d 5c 6s", "As 2h 3d 4c 5s"),  # six-high beats the wheel
        ("As 2h 3d 4c 5s", "As Ah Ad Kc Qs"),
        ("As Ah Kd Kc 3s", "As Ah Qd Qc Ks"),
        ("As Ah Kd Qc Js", "As Ah Kd Qc Ts"),
    ],
)
def test_hand_ranking(stronger, weaker):
    assert best_hand(stronger.split())[0] > best_hand(weaker.split())[0]


def test_best_of_seven_and_seeded_shuffle():
    assert best_hand("Ah Kh Qh Jh Th 2c 2d".split())[0][0] == 8
    assert shuffled_deck(b"a") == shuffled_deck(b"a") != shuffled_deck(b"b")
    assert sorted(shuffled_deck(b"a")) == sorted(DECK)


# ---- blinds and order ----------------------------------------------------


def test_heads_up_button_posts_small_blind_and_acts_first_preflop_last_postflop():
    hand, events = make([1000, 1000])
    assert hand.button == hand.sb_seat == 0 and hand.bb_seat == 1
    assert hand.to_act == 0
    hand.act("call")
    assert hand.to_act == 1 and "check" in legal(hand)  # big blind option
    hand.act("check")
    assert hand.street_name == "flop" and hand.to_act == 1


def test_three_handed_order_and_blind_rotation():
    hand, _ = make([1000] * 3)
    assert (hand.button, hand.sb_seat, hand.bb_seat, hand.to_act) == (0, 1, 2, 0)
    assert next_blinds([0, 1, 2], 2) == (1, 2, 0)
    assert next_blinds([0, 2], 1) == (0, 0, 2)
    assert next_blinds([0, 1, 3], 3) == (1, 3, 0)


# ---- betting -------------------------------------------------------------


def test_nl_min_raise_and_validation():
    hand, _ = make([1000] * 3)
    assert legal(hand)["raise"] == {"action": "raise", "min": 20, "max": 1000}
    for bad in (19, 1001, None, 25.0, True):
        with pytest.raises(IllegalAction):
            hand.act("raise", bad)
    with pytest.raises(IllegalAction):
        hand.act("check")
    hand.act("raise", 50)
    assert legal(hand)["raise"]["min"] == 90


def test_short_all_in_does_not_reopen_betting():
    hand, _ = make([1000, 1000, 130])
    hand.act("raise", 100)  # seat 0
    hand.act("call")  # seat 1
    hand.act("raise", 130)  # seat 2 all-in, only 30 more
    assert hand.to_act == 0 and set(legal(hand)) == {"fold", "call"}


def test_limit_sizes_and_cap():
    hand, _ = make([1000] * 3, variant="limit")
    for target in (20, 30, 40):
        assert legal(hand)["raise"]["min"] == legal(hand)["raise"]["max"] == target
        hand.act("raise", target)
    assert "raise" not in legal(hand)
    hand.act("call")
    hand.act("call")
    assert hand.street_name == "flop" and legal(hand)["raise"]["min"] == 10
    for _ in range(3):
        hand.act("check")
    assert hand.street_name == "turn" and legal(hand)["raise"]["min"] == 20


def test_limit_short_all_in_is_completed_not_stacked():
    hand, _ = make([1000, 1000, 13], variant="limit")
    hand.act("call")  # seat 0
    hand.act("call")  # seat 1
    hand.act("raise", 13)  # BB all-in for less than half a bet
    assert set(legal(hand)) == {"fold", "call"}  # not reopened for seat 0


# ---- settlement ----------------------------------------------------------


def test_side_pots():
    # deal order: seats 1, 2, 0. Short stack 0 holds the best hand, seat 1 second.
    deck = rigged([["Ks", "Kh"], ["Qs", "Qh"], ["As", "Ah"]], ["2c", "7d", "9h", "Jc", "3s"])
    hand, _ = make([100, 300, 500], deck=deck)
    hand.act("raise", 100)
    hand.act("raise", 300)
    events = hand.act("call")
    pots = of_type(events, "showdown")["pots"]
    assert [p["amount"] for p in pots] == [300, 400]
    assert hand.payouts == {"p0": 300, "p1": 400}
    assert [p.stack for p in hand.players] == [300, 400, 200]


def test_split_pot_odd_chip_goes_left_of_button():
    board = ["As", "Ks", "Qs", "Js", "Ts"]  # everyone plays the board
    hand, _ = make([1000] * 3, sb=5, bb=10, deck=rigged([["2c", "3c"], ["2d", "3d"], ["2h", "3h"]], board))
    hand.act("call")
    hand.act("fold")  # SB leaves 5 behind: pot 25
    events = hand.act("check")
    while not hand.complete:
        events = hand.act("check")
    assert hand.payouts == {"p2": 13, "p0": 12}


def test_folds_around_and_uncalled_bet_returns():
    hand, _ = make([1000] * 3)
    hand.act("raise", 500)
    hand.act("fold")
    events = hand.act("fold")
    finished = of_type(events, "hand_finished")
    assert finished["uncalled_returned"]["amount"] == 490
    assert hand.payouts == {"p0": 25}
    assert not any(e["type"] == "showdown" for e in events)


def test_short_big_blind_all_in_is_only_matched_for_what_it_is():
    hand, _ = make([1000, 3])  # BB can only post 3; SB's 5 already covers it
    assert hand.complete
    assert sum(p.stack for p in hand.players) == 1003


@pytest.mark.parametrize("variant", ["nl", "limit"])
def test_random_play_conserves_chips_and_terminates(variant):
    rng = random.Random(7)
    for i in range(1500):
        stacks = [rng.choice([1, 3, 7, 15, 40, 200, 1000]) for _ in range(rng.randint(2, 9))]
        hand, events = make(stacks, variant=variant, deck=shuffled_deck(i.to_bytes(4, "big")))
        steps = 0
        while not hand.complete:
            actions = legal(hand)
            name = rng.choice(list(actions))
            amount = None
            if name == "raise":
                low, high = actions[name]["min"], actions[name]["max"]
                amount = rng.choice([low, high, rng.randint(low, high)])
            events = hand.act(name, amount)
            steps += 1
            assert steps < 500
            assert sum(p.stack + (0 if hand.complete else p.total) for p in hand.players) == sum(stacks)
        assert sum(p.stack for p in hand.players) == sum(stacks)
        assert all(p.stack >= 0 for p in hand.players)
        assert of_type(events, "hand_finished")
