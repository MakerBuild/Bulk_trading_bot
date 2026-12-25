"""The delta-neutral hedge rule.

The strategy's invariant is that the two accounts' positions in a symbol sum to
zero. Rather than mapping each fill event to one hedge order, the hedge size is
derived from that invariant:

    net  = position[maker] + position[taker]
    if |net| >= tolerance:
        market order of -net on the taker account

Fill events are only a trigger to re-evaluate. Deriving the size from state
makes the operation idempotent: running it twice in a row is a no-op, a dropped
fill is picked up by the next trigger or by the reconciler, and crash recovery
needs no fill journal at all.

API v1.0.17 added a lossless `tradeId` to fill updates, so replayed fills can
now also be recognised directly -- `SeenTrades` uses it to keep duplicates out
of the position book. That is a useful second line of defence, but it does not
replace this rule: a trade id only helps with fills that arrive, and says
nothing about fills that are missed, arrive out of order, or happen while the
process is dead. Position-derived sizing covers all of those.

On the happy path the behaviour is exactly what the strategy calls for: a
0.10 BTC partial fill moves net to 0.10 and immediately produces a 0.10 BTC
market hedge on the other account.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Iterable
from dataclasses import dataclass

from .accounts import AccountSession, NotSent, OrderRejected, short_pubkey
from .marketdata import (
    MarketSpec, is_tradeable, round_notional, round_size, touch_text, tradeable_size,
)
from .impact import ImpactBook
from .positions import PositionBook
from .retry import describe

log = logging.getLogger(__name__)


class HedgeLimitExceeded(Exception):
    """Raised when the required hedge is larger than the configured ceiling.

    This means the book disagrees with reality by more than the strategy can
    explain, so the correct response is to halt and flatten rather than fire a
    very large market order.
    """


@dataclass(frozen=True)
class LegRoles:
    """Which account rests the limit order and which ones hedge it.

    In a drawn group the maker rests the order in both phases -- buying (or
    selling) to open, then the opposite, reduce-only, to close -- and the
    hedgers cover each fill with market orders the other way, split by
    `shares`. The hedge rule is the same in both phases: bring the sum of
    every account in the leg back to zero.
    """

    symbol: str
    maker: str
    taker: str
    maker_is_buy: bool
    reduce_only: bool
    # What this leg is filed under. Empty means the market, which is
    # what every leg was until an account pool made two legs on one
    # market possible. Reservations and the hedge lock hang off it:
    # keyed by market, two groups trading BTC-USD would retire each
    # other's in-flight hedges and conclude they were already neutral.
    id: str = ""
    # Every account covering this leg, and each one's share of the hedge.
    # Empty means `taker` alone covers all of it, which is every leg that is
    # not drawn from an account pool.
    #
    # Splitting is what keeps a pool unreadable even as the pairing moves: one
    # maker of $4,000 answered by one taker of $4,000 is a line anyone can
    # draw, and the same $4,000 answered by $1,800, $1,400 and $800 is not.
    takers: tuple[str, ...] = ()
    shares: tuple[float, ...] = ()
    # This cycle's offset, when it was drawn from a range. None leaves
    # the chaser on the market's own number, which is every leg that is
    # not drawn from a pool.
    offset_bps: float | None = None
    # This cycle's cap on one resting order, for the same reason. None
    # leaves the chaser on the market's shared number.
    max_order_size: float | None = None

    @property
    def key(self) -> str:
        return self.id or self.symbol

    @property
    def hedgers(self) -> tuple[str, ...]:
        """The accounts that cover this leg, in share order."""
        return self.takers or (self.taker,)

    @property
    def weights(self) -> tuple[float, ...]:
        """Each hedger's fraction of the hedge. Sums to one."""
        if self.takers and self.shares:
            return self.shares
        return (1.0,) * len(self.hedgers)

    @property
    def accounts(self) -> tuple[str, ...]:
        return (self.maker, *self.hedgers)


@dataclass
class HedgeResult:
    symbol: str
    net_before: float
    hedged_size: float
    is_buy: bool
    skipped_reason: str | None = None
    # Some of it went over HTTP, its socket being down, so no fill will come
    # back to retire its reservation -- only a position read will. The caller
    # should start one rather than leave it to the next reconcile tick.
    settle_by_read: bool = False

    @property
    def acted(self) -> bool:
        return self.hedged_size > 0


class InFlight:
    """Hedge orders submitted but not yet seen as fills.

    Needed because a market order is not instantaneous: between submitting it
    and its fill arriving on the stream, the position book still shows the
    exposure the order was sent to neutralise. Counting the in-flight size
    against net exposure stops a second fill in that window from triggering a
    duplicate hedge.

    Entries expire. If a fill is never seen -- a dropped frame, a rejected
    order -- the reservation must not pin net exposure at a false zero forever.

    Each reservation expires on its own clock. It used to be one running total
    per key with one expiry, and every `add` pushed that expiry out for the
    whole total: a slice that half-filled left its unfilled half reserved for
    as long as new hedges kept arriving, and the pair sat under-hedged by it.

    A slice whose order got no answer at all is different again. It may have
    executed -- that is what a timeout means -- so releasing it re-hedges
    exposure that may already be covered (a live run sent three duplicate
    hedges this way), and letting it lapse after the usual couple of seconds
    does the same a little later. It is held as *doubtful* instead, for up to
    `doubt_ttl_s`, and retired by `settle_doubtful` once a position read that
    began after it was sent has replaced the guess with the exchange's answer.
    """

    def __init__(self, ttl_ms: int = 2000, doubt_ttl_s: float = 30.0):
        self.ttl_s = ttl_ms / 1000.0
        self.doubt_ttl_s = doubt_ttl_s
        self._entries: dict[str, list[_Reservation]] = {}

    def add(self, symbol: str, delta: float, *, awaiting_answer: bool = False) -> None:
        """Reserve `delta` against `symbol`.

        `awaiting_answer` is for an order just sent: its reservation must not
        lapse while the request is still open. The ordinary TTL is two
        seconds and the request timeout is ten, so a reservation timed from
        the send was gone before a slow answer could say what happened --
        and whatever `hold_in_doubt` moved over then was a guess, not the
        remainder. `answered` starts the ordinary clock once the reply is in;
        `doubt_ttl_s` bounds it meanwhile, in case no reply ever is.
        """
        if delta == 0:
            return
        now = time.monotonic()
        self._entries.setdefault(symbol, []).append(
            _Reservation(
                delta=delta,
                sent_at=now,
                expires_at=now + (self.doubt_ttl_s if awaiting_answer else self.ttl_s),
                awaiting=awaiting_answer,
            )
        )

    def answered(self, symbol: str) -> None:
        """Start the ordinary clock on reservations whose order has replied."""
        now = time.monotonic()
        for entry in self._entries.get(symbol, ()):
            if entry.awaiting:
                entry.awaiting = False
                entry.expires_at = now + self.ttl_s

    def hold_in_doubt(self, symbol: str, delta: float) -> None:
        """Keep what is still reserved of `delta` until a fresh read settles it.

        Only what is still reserved. A fill for the order may already have
        arrived on the stream and retired part or all of the reservation
        while the request itself went unanswered; re-reserving the full size
        then counted the filled part twice -- the net read as over-hedged,
        and the next hedge would have gone the other way. Moving the
        remainder keeps the total exactly as it was and changes only how
        long it lives.
        """
        if delta == 0:
            return
        reserved = sum(
            abs(entry.delta)
            for entry in self._live(symbol)
            if not entry.doubtful and (entry.delta > 0) == (delta > 0)
        )
        moved = min(abs(delta), reserved)
        if moved <= 0:
            return
        signed = moved if delta > 0 else -moved
        self.consume(symbol, signed)
        now = time.monotonic()
        self._entries.setdefault(symbol, []).append(
            _Reservation(
                delta=signed, sent_at=now, expires_at=now + self.doubt_ttl_s,
                doubtful=True,
            )
        )

    def settle_doubtful(
        self, read_started_at: float, keys: Iterable[str] | None = None
    ) -> None:
        """Drop doubtful reservations a position read has since accounted for.

        Only those sent before the read began: the read reflects whatever
        they did, so the book now carries it and the reservation would count
        it twice. And only for the legs in `keys`, when the read covered only
        their accounts -- every leg, when it was the whole pool.
        """
        for symbol in list(self._entries) if keys is None else [
            key for key in keys if key in self._entries
        ]:
            self._entries[symbol] = [
                entry for entry in self._entries[symbol]
                if not (entry.doubtful and entry.sent_at < read_started_at)
            ]
            if not self._entries[symbol]:
                del self._entries[symbol]

    def consume(self, symbol: str, delta: float) -> None:
        """Retire part of a reservation as its fill arrives.

        Only reduces toward zero, and only for fills in the same direction as
        the outstanding reservation -- a maker fill on the other side must not
        cancel out a pending hedge. Oldest first, ordinary before doubtful: a
        fill is far likelier to belong to an order that is being answered.
        """
        if delta == 0:
            return
        entries = self._live(symbol)
        remaining = abs(delta)
        for entry in sorted(entries, key=lambda e: (e.doubtful, e.sent_at)):
            if remaining <= 0:
                break
            if (entry.delta > 0) != (delta > 0):
                continue
            taken = min(abs(entry.delta), remaining)
            remaining -= taken
            entry.delta -= taken if entry.delta > 0 else -taken
        self._entries[symbol] = [e for e in entries if e.delta != 0]
        if not self._entries[symbol]:
            del self._entries[symbol]

    def total(self, symbol: str) -> float:
        return sum(entry.delta for entry in self._live(symbol))

    def clear(self, symbol: str | None = None) -> None:
        if symbol is None:
            self._entries.clear()
        else:
            self._entries.pop(symbol, None)

    def _live(self, symbol: str) -> list[_Reservation]:
        now = time.monotonic()
        entries = [e for e in self._entries.get(symbol, ()) if now <= e.expires_at]
        if entries:
            self._entries[symbol] = entries
        else:
            self._entries.pop(symbol, None)
        return entries


@dataclass
class _Reservation:
    delta: float
    sent_at: float
    expires_at: float
    doubtful: bool = False
    # Sent, and no reply yet. See `InFlight.add`.
    awaiting: bool = False


class HedgeInDoubt(Exception):
    """A hedge slice got no answer: it may or may not have executed.

    Its reservation is held until a fresh position read settles it. The caller
    should treat the book as suspect and read before hedging again.
    """


class Hedger:
    """Restores delta neutrality for one symbol at a time."""

    def _expected_impact_bps(
        self, symbol: str, size: float, is_buy: bool
    ) -> float | None:
        """Slippage the published curve predicts for this hedge, if any.

        Returns None when no curve has been published for the market, which is
        the case for every mainnet market at the time of writing. A guard with
        no data does not fire.
        """
        if self.impact is None:
            return None
        return self.impact.bps_for(symbol, size, is_buy)

    def __init__(
        self,
        *,
        book: PositionBook,
        sessions: dict[str, AccountSession],
        specs: dict[str, MarketSpec],
        tolerance_lots: float = 1.0,
        max_hedge_size: dict[str, float] | None = None,
        in_flight_ttl_ms: int = 2000,
        impact: ImpactBook | None = None,
        max_impact_bps: float = 0.0,
        feed=None,
    ):
        self.book = book
        self.sessions = sessions
        # Only ever read for the touch written into the hedge's log line, which
        # is why it is optional: a Hedger built without one still hedges, it
        # just cannot say what the book looked like beforehand.
        self.feed = feed
        self.impact = impact
        self.max_impact_bps = max_impact_bps
        self.specs = specs
        self.tolerance_lots = tolerance_lots
        self.max_hedge_size = max_hedge_size or {}
        self.in_flight = InFlight(in_flight_ttl_ms)
        # Told of every slice before it goes out and of every one refused --
        # the liquidation guard, so that a hedge of ours shrinking an account
        # is not taken for a liquidation. Set by the strategy that owns both.
        self.own_orders = None
        # One lock per symbol. Fills arrive faster than orders round-trip, so
        # without this two triggers could both read the same non-zero net and
        # each fire a full-size hedge, overshooting into the opposite exposure.
        self._locks: dict[str, asyncio.Lock] = {}

    def _lock(self, symbol: str) -> asyncio.Lock:
        if symbol not in self._locks:
            self._locks[symbol] = asyncio.Lock()
        return self._locks[symbol]

    def tolerance(self, symbol: str) -> float:
        return self.specs[symbol].lot_size * self.tolerance_lots

    def sweeps_bid(self, roles: LegRoles) -> bool:
        """Whether this leg's hedge, as things stand, sells -- and so takes bids.

        Usually the opposite of the maker's own side: a maker that bought is
        covered by a sale. Not always. A leg that is over-hedged is brought
        back by trading the maker's way, and that order sweeps the OTHER side
        -- where another group's order of ours may be resting. With nothing to
        hedge it is the maker's side, which is the one the caller would mark.
        """
        net = self.effective_net(roles)
        return net > 0 if net else roles.maker_is_buy

    def effective_net(self, roles: LegRoles) -> float:
        """Net exposure including hedges that are already on their way.

        Summed over every account in the leg, not just two. A hedge split
        three ways is still one position that has to add up to zero, and
        reading only the first hedger would report the other two's coverage as
        missing -- and hedge it again.
        """
        total = self.book.effective(roles.maker, roles.symbol)
        for pubkey in roles.hedgers:
            total += self.book.effective(pubkey, roles.symbol)
        return total + self.in_flight.total(roles.key)

    def note_taker_fill(self, key: str, signed_size: float) -> None:
        """Retire an in-flight reservation once its hedge fill lands."""
        self.in_flight.consume(key, signed_size)

    def _destination(self, slices: list[tuple[str, float]]) -> str:
        """Where a hedge is going, named so the fills under it can be matched.

        One slice reads as it always did. Several name each account and its
        own size, because that is what the next three log lines will say and
        a reader should not have to add them up to believe the first one.
        """
        if len(slices) == 1:
            return f"on {self._name(slices[0][0])}"
        return "across " + ", ".join(
            f"{self._name(pubkey)} {piece:.8f}" for pubkey, piece in slices
        )

    def _name(self, pubkey: str) -> str:
        """An account's short name for a message, or its pubkey."""
        session = self.sessions.get(pubkey)
        return session.name if session is not None else short_pubkey(pubkey)

    def _slice(
        self, roles: LegRoles, size: float, spec, price: float | None = None
    ) -> list[tuple[str, float]]:
        """Split one hedge across the leg's hedgers, by their shares.

        Rounding is settled by giving the remainder to the last slice, so the
        pieces add up to exactly the hedge rather than to a lot less or a lot
        more -- an under-hedge leaves the group directional by the difference,
        and there is nothing to notice it until the reconciler runs.

        A slice below what the market accepts is dropped and its weight handed
        on: an order the exchange will not take is not a smaller hedge, it is
        a missing one. The notional floor is usually the one that binds:
        ETH-USD admits a lot of 0.0001 -- about forty cents -- and refuses
        any order under $50. Asking for more pieces than the size can carry
        therefore yields fewer pieces, not rejected ones -- which is what the
        settings file has always promised `max_takers` does.

        With one hedger, or when the split cannot survive that floor, this
        returns the whole hedge to the first account. The hedge itself was
        already checked against the same floor before we got here, so the
        undivided order is one the exchange will take.
        """
        hedgers, weights = roles.hedgers, roles.weights
        if len(hedgers) == 1:
            return [(hedgers[0], size)]

        pieces: list[tuple[str, float]] = []
        placed = 0.0
        for pubkey, weight in zip(hedgers[:-1], weights[:-1], strict=False):
            piece = tradeable_size(spec, size * weight, price)
            if not piece:
                continue
            pieces.append((pubkey, piece))
            placed += piece

        remainder = round_size(size - placed, spec)
        if is_tradeable(spec, remainder, price):
            pieces.append((hedgers[-1], remainder))
        elif pieces:
            # Too small to send on its own: fold it into the last real slice
            # rather than leaving the hedge short by it.
            pubkey, piece = pieces[-1]
            pieces[-1] = (pubkey, round_size(piece + remainder, spec))
        else:
            return [(hedgers[0], size)]
        return pieces

    def maker_must_close(self, roles: LegRoles) -> bool:
        """Whether a closing leg's imbalance is one only its maker can trade away.

        A closing hedge is reduce-only, so it can only shrink what a hedger
        holds: buy back a short, sell a long. When the hedgers have closed
        MORE than the maker, the rule asks for the opposite -- a sale from an
        account that is short -- and the exchange takes that order and fills
        none of it. A live exit sent one every two seconds for 22 minutes, and
        the leg waited on it all that time, because it trades only once
        neutral. The maker is the side still holding too much, so its own
        close is what evens the two out.
        """
        if not roles.reduce_only:
            return False
        net = self.effective_net(roles)
        if abs(net) < self.tolerance(roles.symbol):
            return False
        held = [self.book.effective(pubkey, roles.symbol) for pubkey in roles.hedgers]
        return not any(size > 0 if net > 0 else size < 0 for size in held)

    def maker_surplus(self, roles: LegRoles, mark_price: float | None = None) -> float:
        """What the maker of a closing leg should close at once to even it out.

        0 when there is nothing of the kind, or it is too small an order.
        """
        if not self.maker_must_close(roles):
            return 0.0
        net = self.effective_net(roles)
        held = self.book.effective(roles.maker, roles.symbol)
        if (held > 0) != (net > 0):
            return 0.0
        return tradeable_size(
            self.specs[roles.symbol], min(abs(net), abs(held)), mark_price
        )

    def actionable_hedge(self, roles: LegRoles, mark_price: float | None = None) -> float:
        """Hedge size that could actually be submitted right now.

        Returns 0 when the imbalance exists but cannot be traded -- below one
        lot, below the market's minimum notional, or one no hedger can reduce
        (`maker_must_close`). Distinguishing "neutral"
        from "imbalanced but untradeable" matters: treating the latter as
        outstanding work makes the strategy wait forever for a hedge that can
        never be placed.
        """
        symbol = roles.symbol
        spec = self.specs[symbol]
        net = self.effective_net(roles)

        if abs(net) < self.tolerance(symbol) or self.maker_must_close(roles):
            return 0.0
        # With no price the hedge still goes, on the lot alone: see
        # `tradeable_size`.
        return tradeable_size(spec, abs(net), mark_price)

    def untradeable_residual(self, roles: LegRoles, mark_price: float | None = None) -> float:
        """Signed imbalance too small to hedge. 0 when neutral.

        Not one that waits on the maker's close: that is tradeable, only not
        by a hedger.
        """
        net = self.effective_net(roles)
        if abs(net) < self.tolerance(roles.symbol) or self.maker_must_close(roles):
            return 0.0
        if self.actionable_hedge(roles, mark_price) > 0:
            return 0.0
        return net

    async def hedge(
        self,
        roles: LegRoles,
        mark_price: float | None = None,
        suspended=None,
    ) -> HedgeResult:
        """Bring `roles.symbol` back to neutral, if it has drifted.

        Safe to call redundantly -- it is a no-op when already neutral.

        `suspended`, when given, is asked once the leg's lock is held -- the
        last point before anything is sent. The caller's own check comes
        before the wait for this lock, and the liquidation guard can start
        closing out during that wait; a hedge sent after it would open the
        opposite of each close.
        """
        symbol = roles.symbol
        spec = self.specs[symbol]

        async with self._lock(roles.key):
            if suspended is not None and suspended():
                return HedgeResult(symbol, 0.0, 0.0, False, "hedging suspended")
            net = self.effective_net(roles)
            tolerance = self.tolerance(symbol)

            if abs(net) < tolerance:
                return HedgeResult(symbol, net, 0.0, False, "within tolerance")

            ceiling = self.max_hedge_size.get(symbol)
            if ceiling is not None and abs(net) > ceiling:
                # Every account in the leg, because this message is the one an
                # operator reads at a halt and it has to add up to `net`. It
                # used to print `roles.taker`, the FIRST hedger, so a leg with
                # three of them reported a maker and a taker whose sum was not
                # the number in the same sentence.
                held = " ".join(
                    f"{self._name(pubkey)}={self.book.effective(pubkey, symbol):+.8f}"
                    for pubkey in roles.accounts
                )
                raise HedgeLimitExceeded(
                    f"{symbol}: required hedge {abs(net):.8f} exceeds ceiling "
                    f"{ceiling:.8f} ({held})"
                )

            # net > 0 means the pair is net long, so the taker sells.
            is_buy = net < 0
            if self.maker_must_close(roles):
                return HedgeResult(
                    symbol, net, 0.0, is_buy, "only the maker's close can reduce it"
                )
            price = mark_price or 0.0
            size = tradeable_size(spec, abs(net), price)
            if not size:
                # Too small to trade. The residual is left for the reconciler,
                # which will clear it once it grows past the floor or the
                # position is closed outright.
                below = (
                    "lot size" if round_size(abs(net), spec) < spec.lot_size
                    else "min notional"
                )
                return HedgeResult(symbol, net, 0.0, is_buy, f"below {below}")

            expected_bps = self._expected_impact_bps(symbol, size, is_buy)
            if (
                self.max_impact_bps > 0
                and expected_bps is not None
                and expected_bps > self.max_impact_bps
            ):
                # A market this thin is a reason to stop, not to trade through:
                # the hedge cannot be shrunk without leaving the pair
                # directional, so the choice is to pay the slippage or halt.
                raise HedgeLimitExceeded(
                    f"{symbol}: hedging {size:.8f} would cost about "
                    f"{expected_bps:.1f} bps, over the "
                    f"{self.max_impact_bps:.1f} bps ceiling"
                )

            slices = self._slice(roles, size, spec, price)
            # The book as it stands BEFORE the order goes out. Read here and
            # not from the fill that comes back, because by then this order has
            # eaten the depth it is about to eat: a touch taken afterwards is
            # the result, not the reference it has to be compared against. The
            # difference between this ask and the price the fill returns is the
            # slippage, and nothing else in the system records it -- the
            # exchange publishes no impact curve for these markets (404 on
            # every one), so it cannot be predicted either.
            touch = touch_text(self.feed, symbol) if self.feed is not None else ""
            log.info(
                "hedge %s: net=%+.8f -> %s %.8f %s%s%s",
                symbol,
                net,
                "BUY" if is_buy else "SELL",
                size,
                # Every account it is going to, with its share. This used to
                # name `slices[0]` alone, so a hedge split three ways was
                # announced as one order on one account and the line under it
                # showed three fills the reader had to reconcile by hand.
                self._destination(slices),
                " (reduce-only)" if roles.reduce_only else "",
                f" {touch}" if touch else "",
            )

            # Every slice at once. They go to different accounts, so nothing
            # orders them, and sending them in turn made each wait out the one
            # before: on a live run the second slice landed ~350ms after the
            # first, every time, while the price it was chasing moved on.
            #
            # Reserve before sending. The fill for an order may arrive before
            # `market()` returns, and the reservation has to already be there
            # for the fill handler to retire it.
            for pubkey, piece in slices:
                self.in_flight.add(
                    roles.key, piece if is_buy else -piece, awaiting_answer=True
                )
                # Before sending, for the same reason: its position update can
                # land before the answer does.
                if self.own_orders is not None:
                    self.own_orders.note_own_order(
                        pubkey, symbol, piece if is_buy else -piece
                    )
            sent = 0.0
            over_http = 0
            failures: list[BaseException] = []
            doubtful: list[BaseException] = []
            try:
                results = await asyncio.gather(
                    *(
                        self.sessions[pubkey].hedge_market(
                            symbol, is_buy, piece, reduce_only=roles.reduce_only
                        )
                        for pubkey, piece in slices
                    ),
                    return_exceptions=True,
                )
                for (pubkey, piece), result in zip(slices, results, strict=True):
                    signed = piece if is_buy else -piece
                    if result is True:
                        # Sent over HTTP: accepted, but its fill will not come
                        # back on the socket that is down, so nothing would
                        # retire the reservation except its clock -- and two
                        # seconds later the leg would read as unhedged and be
                        # hedged again. Held until a read begun after it.
                        self.in_flight.hold_in_doubt(roles.key, signed)
                        over_http += 1
                        sent += piece
                    elif isinstance(result, (OrderRejected, NotSent)):
                        # The exchange answered no, so this slice never traded
                        # and its exposure is still real. Releasing only its
                        # reservation lets the next trigger retry exactly the
                        # part that failed -- the slices that did go out are
                        # covered and must not be hedged twice.
                        self.in_flight.consume(roles.key, signed)
                        if self.own_orders is not None:
                            self.own_orders.withdraw_own_order(pubkey, symbol, signed)
                        failures.append(result)
                    elif isinstance(result, BaseException):
                        # No answer at all -- a timeout or a dropped socket. It
                        # may have executed, and treating it as never sent is
                        # how a live run hedged the same exposure three times.
                        # What is still reserved of it is held until a
                        # position read says what happened.
                        self.in_flight.hold_in_doubt(roles.key, signed)
                        doubtful.append(result)
                    else:
                        sent += piece
            finally:
                # The replies are in -- or the wait was cut off -- so whatever
                # is still reserved for these slices goes onto the ordinary
                # clock. The doubtful ones already moved to their own.
                self.in_flight.answered(roles.key)
            if failures or doubtful:
                if sent > 0:
                    # Some of it is covered. The reconciler re-derives the
                    # remainder from positions, so the partial cover is not
                    # lost; raising here still reports the failure.
                    log.warning(
                        "hedge %s: %d of %d slices sent, %d rejected, %d unanswered",
                        symbol, len(slices) - len(failures) - len(doubtful),
                        len(slices), len(failures), len(doubtful),
                    )
                if over_http and not doubtful:
                    # What went over HTTP is settled by a read whatever else
                    # happened, and this is the outcome that starts one.
                    raise HedgeInDoubt(
                        f"{symbol}: {over_http} hedge slice(s) went over HTTP and "
                        f"{len(failures)} failed ({describe(failures[0])}) -- held "
                        "until positions are re-read"
                    ) from failures[0]
                if doubtful:
                    raise HedgeInDoubt(
                        f"{symbol}: {len(doubtful)} hedge slice(s) got no answer "
                        f"({describe(doubtful[0])}) -- held until positions are re-read"
                    ) from doubtful[0]
                raise failures[0]
            size = sent

            if price > 0:
                log.debug(
                    "hedged %s notional=$%s%s",
                    symbol,
                    round_notional(size * price),
                    f" impact~{expected_bps:.1f}bps" if expected_bps is not None else "",
                )
            return HedgeResult(symbol, net, size, is_buy, settle_by_read=over_http > 0)
