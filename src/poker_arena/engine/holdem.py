"""Server-authoritative Limit/No-Limit Hold'em engine.

Per-room variant config, standard heads-up blind/button rules, side pots,
split pots. Clients never compute pots. See DESIGN.md sections 3 and 7.

One `Hand` object plays one hand. It does no I/O and knows nothing about time:
every state change is returned as a list of public event dicts, which the room
layer stamps with sequence numbers and delivers.
"""

from collections.abc import Sequence
from dataclasses import dataclass, field

from .cards import CATEGORY_NAMES, best_hand

LIMIT, NL = "limit", "nl"
STREETS = ("preflop", "flop", "turn", "river")
LIMIT_MAX_BETS = 4  # per street: a bet plus three raises (the big blind is the preflop bet)


class IllegalAction(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass
class Player:
    seat: int
    player_id: str
    stack: int
    hole: list[str] = field(default_factory=list)
    bet: int = 0  # committed this street
    total: int = 0  # committed this hand
    folded: bool = False
    acted_level: int | None = None  # current_bet when last acted on this street

    @property
    def all_in(self) -> bool:
        return self.stack == 0 and not self.folded


def next_blinds(seats: Sequence[int], prev_bb: int | None) -> tuple[int, int, int]:
    """(button, small blind, big blind) seats for the next hand.

    The big blind advances to the next occupied seat, so nobody posts it twice
    in a row; small blind and button are the players before it. Heads-up the
    button is the small blind.
    """
    order = sorted(seats)
    if len(order) < 2:
        raise ValueError("need at least two players")
    if prev_bb is None:
        bb_index = 1 if len(order) == 2 else 2  # first hand: button on lowest seat
    else:
        bb_index = next((i for i, s in enumerate(order) if s > prev_bb), 0)
    bb = order[bb_index]
    sb = order[bb_index - 1]
    button = sb if len(order) == 2 else order[bb_index - 2]
    return button, sb, bb


class Hand:
    def __init__(
        self,
        *,
        variant: str,
        sb: int,
        bb: int,
        players: Sequence[tuple[int, str, int]],  # (seat, player_id, stack)
        button: int,
        sb_seat: int,
        bb_seat: int,
        deck: Sequence[str],
    ) -> None:
        if variant not in (LIMIT, NL):
            raise ValueError(f"unknown variant {variant!r}")
        if len(players) < 2 or any(stack <= 0 for _, _, stack in players):
            raise ValueError("need at least two players with chips")
        self.variant = variant
        self.sb = sb
        self.bb = bb
        self.players = [Player(*p) for p in sorted(players)]
        self.by_seat = {p.seat: p for p in self.players}
        self.button = button
        self.sb_seat = sb_seat
        self.bb_seat = bb_seat
        self._deck = list(deck)
        self.board: list[str] = []
        self.street = 0
        self.current_bet = 0
        self.last_raise = bb  # NL minimum raise increment
        self.bet_count = 0  # Limit cap counter
        self.full_level = 0  # Limit: highest street total reached by a full bet/raise
        self.to_act: int | None = None
        self.complete = False
        self.payouts: dict[str, int] = {}
        self._start_stacks = {p.player_id: p.stack for p in self.players}

    # ---- queries ---------------------------------------------------------

    @property
    def pot(self) -> int:
        return sum(p.total for p in self.players)

    @property
    def street_name(self) -> str:
        return STREETS[self.street]

    def snapshot(self) -> list[dict]:
        return [
            {
                "player_id": p.player_id,
                "seat": p.seat,
                "stack": p.stack,
                "bet": p.bet,
                "folded": p.folded,
                "all_in": p.all_in,
            }
            for p in self.players
        ]

    def _order_after(self, seat: int) -> list[Player]:
        """All players clockwise starting left of `seat` (ending with `seat`)."""
        return [p for p in self.players if p.seat > seat] + [p for p in self.players if p.seat <= seat]

    def _others_can_act(self, player: Player) -> bool:
        return any(p is not player and not p.folded and p.stack > 0 for p in self.players)

    def to_call(self, player: Player) -> int:
        target = self.current_bet
        if not self._others_can_act(player):
            # Everyone else is all-in or folded: only match what they really put in
            # (a short blind can leave current_bet above any live commitment).
            target = max((p.bet for p in self.players if p is not player and not p.folded), default=0)
        return min(max(target - player.bet, 0), player.stack)

    def _limit_size(self) -> int:
        return self.bb if self.street < 2 else 2 * self.bb

    def _raise_bounds(self, p: Player) -> tuple[int, int] | None:
        """Legal (min, max) "raise to" street totals, or None if raising is closed."""
        all_in_to = p.bet + p.stack
        if all_in_to <= self.current_bet or not self._others_can_act(p):
            return None
        if p.acted_level is not None:
            # Already acted: only a full raise since then reopens the betting.
            full = self.last_raise if self.variant == NL else (self._limit_size() + 1) // 2
            if self.current_bet - p.acted_level < full:
                return None
        if self.variant == NL:
            low = self.current_bet + self.last_raise if self.current_bet else self.bb
            return min(low, all_in_to), all_in_to
        if self.bet_count >= LIMIT_MAX_BETS:
            return None
        # From the last full level, so a short all-in is "completed" to a full bet.
        target = min(self.full_level + self._limit_size(), all_in_to)
        return target, target

    def legal_actions(self) -> list[dict]:
        if self.to_act is None:
            return []
        p = self.by_seat[self.to_act]
        actions: list[dict] = [{"action": "fold"}]
        if self.to_call(p) == 0:
            actions.append({"action": "check"})
        else:
            actions.append({"action": "call", "amount": self.to_call(p)})
        bounds = self._raise_bounds(p)
        if bounds:
            actions.append({"action": "raise", "min": bounds[0], "max": bounds[1]})
        return actions

    def validate(self, action: str, amount: int | None = None) -> None:
        """Raise IllegalAction unless (action, amount) may be applied right now."""
        legal = {a["action"]: a for a in self.legal_actions()}
        if action not in legal:
            raise IllegalAction("illegal_action", f"{action!r} is not a legal action now")
        if action == "raise":
            low, high = legal["raise"]["min"], legal["raise"]["max"]
            if type(amount) is not int or not low <= amount <= high:
                raise IllegalAction("bad_amount", f"raise amount must be an integer in [{low}, {high}]")

    # ---- transitions -----------------------------------------------------

    def start(self) -> list[dict]:
        """Post blinds and deal. Hole cards are in `by_seat[seat].hole` afterwards."""
        blinds = []
        for seat, size, kind in ((self.sb_seat, self.sb, "sb"), (self.bb_seat, self.bb, "bb")):
            p = self.by_seat[seat]
            paid = min(size, p.stack)
            self._put(p, paid)
            blinds.append({"player_id": p.player_id, "seat": seat, "blind": kind, "amount": paid})
        self.current_bet = self.full_level = self.bb
        self.bet_count = 1
        order = self._order_after(self.button)
        for _ in range(2):
            for p in order:
                p.hole.append(self._deck.pop(0))
        events = [
            {
                "type": "hand_started",
                "dealer_seat": self.button,
                "sb_seat": self.sb_seat,
                "bb_seat": self.bb_seat,
                "blinds": blinds,
                "pot": self.pot,
                "stacks": self.snapshot(),
            }
        ]
        self._advance(self.bb_seat, events)
        return events

    def act(self, action: str, amount: int | None = None, *, auto: bool = False) -> list[dict]:
        self.validate(action, amount)
        p = self.by_seat[self.to_act]
        paid = 0
        if action == "fold":
            p.folded = True
        elif action == "call":
            paid = self.to_call(p)
            self._put(p, paid)
        elif action == "raise":
            paid = amount - p.bet
            self._put(p, paid)
            if self.variant == NL:
                if amount - self.current_bet >= self.last_raise:
                    self.last_raise = amount - self.current_bet
            elif amount - self.full_level >= (self._limit_size() + 1) // 2:
                self.bet_count += 1
                self.full_level = amount
            self.current_bet = amount
        p.acted_level = self.current_bet
        events = [
            {
                "type": "player_acted",
                "player_id": p.player_id,
                "seat": p.seat,
                "street": self.street_name,
                "action": action,
                "amount": paid,
                "street_total": p.bet,
                "all_in": p.all_in,
                "auto": auto,
                "pot": self.pot,
                "stacks": self.snapshot(),
            }
        ]
        self._advance(p.seat, events)
        return events

    def _put(self, p: Player, chips: int) -> None:
        p.stack -= chips
        p.bet += chips
        p.total += chips

    def _needs_action(self, p: Player) -> bool:
        if p.folded or p.stack == 0:
            return False
        if self.to_call(p) > 0:
            return True
        return p.acted_level is None and self._others_can_act(p)

    def _advance(self, after_seat: int, events: list[dict]) -> None:
        """Pick the next actor, dealing further streets / settling as needed."""
        self.to_act = None
        while True:
            live = [p for p in self.players if not p.folded]
            if len(live) == 1:
                self._settle(events, showdown=False)
                return
            for p in self._order_after(after_seat):
                if self._needs_action(p):
                    self.to_act = p.seat
                    return
            if self.street == 3:
                self._settle(events, showdown=True)
                return
            self.street += 1
            count = 3 if self.street == 1 else 1
            self._deck.pop(0)  # burn
            cards = [self._deck.pop(0) for _ in range(count)]
            self.board += cards
            for p in self.players:
                p.bet = 0
                p.acted_level = None
            self.current_bet = self.full_level = 0
            self.last_raise = self.bb
            self.bet_count = 0
            events.append(
                {
                    "type": "board_revealed",
                    "street": self.street_name,
                    "cards": cards,
                    "board": list(self.board),
                    "pot": self.pot,
                    "stacks": self.snapshot(),
                }
            )
            after_seat = self.button

    # ---- settlement ------------------------------------------------------

    def _return_uncalled(self) -> dict | None:
        ranked = sorted(self.players, key=lambda p: p.total, reverse=True)
        excess = ranked[0].total - ranked[1].total
        if excess <= 0:
            return None
        p = ranked[0]
        p.total -= excess
        p.bet = max(p.bet - excess, 0)
        p.stack += excess
        return {"player_id": p.player_id, "seat": p.seat, "amount": excess}

    def _pots(self) -> list[tuple[int, list[Player]]]:
        """Main pot first, then side pots: (amount, eligible players)."""
        live = [p for p in self.players if not p.folded]
        pots: list[tuple[int, list[Player]]] = []
        floor = 0
        for level in sorted({p.total for p in live}):
            amount = sum(min(p.total, level) - min(p.total, floor) for p in self.players)
            eligible = [p for p in live if p.total >= level]
            floor = level
            if amount:
                pots.append((amount, eligible))
        dead = sum(max(p.total - floor, 0) for p in self.players)  # folded chips above all live stakes
        if dead:
            amount, eligible = pots[-1]
            pots[-1] = (amount + dead, eligible)
        return pots

    def _settle(self, events: list[dict], *, showdown: bool) -> None:
        returned = self._return_uncalled()
        pots = self._pots()
        live = [p for p in self.players if not p.folded]
        scores = {p.player_id: best_hand(p.hole + self.board) for p in live} if showdown else {}
        won = {p.player_id: 0 for p in self.players}
        pot_results = []
        clockwise = self._order_after(self.button)
        for amount, eligible in pots:
            if showdown:
                top = max(scores[p.player_id][0] for p in eligible)
                winners = [p for p in clockwise if p in eligible and scores[p.player_id][0] == top]
            else:
                winners = eligible
            share, odd = divmod(amount, len(winners))
            paid = []
            for i, p in enumerate(winners):
                chips = share + (1 if i < odd else 0)  # odd chips go left of the button first
                won[p.player_id] += chips
                paid.append({"player_id": p.player_id, "amount": chips})
            pot_results.append(
                {"amount": amount, "eligible": [p.player_id for p in eligible], "winners": paid}
            )
        for p in self.players:
            p.stack += won[p.player_id]
        self.payouts = {pid: chips for pid, chips in won.items() if chips}
        payouts = [{"player_id": pid, "amount": chips} for pid, chips in self.payouts.items()]

        if showdown:
            hands = []
            for p in clockwise:
                if not p.folded:
                    score, five = scores[p.player_id]
                    hands.append(
                        {
                            "player_id": p.player_id,
                            "seat": p.seat,
                            "cards": list(p.hole),
                            "best": five,
                            "rank": CATEGORY_NAMES[score[0]],
                        }
                    )
            events.append(
                {
                    "type": "showdown",
                    "board": list(self.board),
                    "hands": hands,
                    "pots": pot_results,
                    "payouts": payouts,
                }
            )
        events.append(
            {
                "type": "hand_finished",
                "board": list(self.board),
                "payouts": payouts,
                "uncalled_returned": returned,
                "chips": [
                    {
                        "player_id": p.player_id,
                        "seat": p.seat,
                        "stack": p.stack,
                        "net": p.stack - self._start_stacks[p.player_id],
                    }
                    for p in self.players
                ],
            }
        )
        self.complete = True
        self.to_act = None
