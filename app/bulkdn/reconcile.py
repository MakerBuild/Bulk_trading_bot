"""Startup synchronisation, periodic reconciliation, and flattening.

Recovery is built on a simple premise: after a crash, the only trustworthy
record of what the bot owns is the exchange. State on disk says what the bot was
*trying* to do; positions and open orders say what actually happened. Startup
reads the latter over HTTP -- not the WS stream, which has not delivered a
snapshot yet -- and reconciles the difference.

Because the hedge rule derives size from position rather than from a fill
journal, recovery needs no replay: read both accounts, compute net, correct it.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Sequence

from .accounts import AccountSession, OrderRejected
from .config import TakerConfig
from .feed import MarketFeed
from .hedger import Hedger, LegRoles
from .marketdata import min_order_size, round_size, tradeable_size
from .positions import PositionBook
from .retry import describe
from .taking import (
    FILLED_STATUSES,
    NO_FILL_GRACE_S,
    SAY_AGAIN_S,
    SLICE_SHARE_OF_EXPOSURE,
    Wait,
    plan_slice,
)

log = logging.getLogger(__name__)

# How long a flatten pass waits for a read to show the closes it sent, and
# how often it asks. A close that fully filled usually shows on the first read;
# one that did not -- a partial fill, an account that cannot be read -- is
# given up on after this and the next pass closes what is left.
FLATTEN_SETTLE_S = 5.0
FLATTEN_READ_INTERVAL_S = 0.25
# The pause before retrying after a close the exchange refused or never
# answered. Going again at once mostly meets the same refusal -- a throttle
# answers every request inside its window.
FLATTEN_RETRY_PAUSE_S = 1.0


async def sync_positions(sessions: Sequence[AccountSession], book: PositionBook) -> None:
    """Read every account's positions over HTTP, and apply them on the loop.

    The SDK's HTTP client is synchronous, so the READS go to a thread --
    calling them from the event loop would stall the WebSocket receive loop
    and delay every fill and hedge behind a round trip per account.

    The WRITES do not. The book is the event loop's: fills and position
    updates land in it from there, and the hedger reads it from there. This
    used to apply each account's answer from the worker thread, racing both.
    """
    reads, failures = await asyncio.to_thread(_read_all, list(sessions))
    for session, parsed, requested_at in reads:
        _apply(session, parsed, requested_at, book)
    _raise_first(failures)


def sync_positions_http(sessions: Sequence[AccountSession], book: PositionBook) -> None:
    """Load authoritative positions for every account over HTTP, blocking.

    Only for callers with no event loop to protect -- the command line
    before anything is connected, and tests. Anything running beside a live
    socket uses `sync_positions`.
    """
    reads, failures = _read_all(list(sessions))
    for session, parsed, requested_at in reads:
        _apply(session, parsed, requested_at, book)
    _raise_first(failures)


def _raise_first(failures: list[tuple[AccountSession, BaseException]]) -> None:
    """Report a partial read as the failure it is, after keeping what worked."""
    if not failures:
        return
    session, exc = failures[0]
    if len(failures) > 1:
        log.error(
            "position read failed on %d account(s): %s",
            len(failures), ", ".join(s.name for s, _ in failures),
        )
    raise exc


def _read_all(
    sessions: Sequence[AccountSession],
) -> tuple[list[tuple[AccountSession, list, float]], list[tuple[AccountSession, BaseException]]]:
    """Each account's positions, with when its request was sent, and what failed.

    One account's failure does not throw the rest away. It used to: a single
    429 on one account of a hundred discarded ninety-nine good answers, and
    the caller -- waiting on a fresh book to hedge -- waited for all of them
    again.
    """
    reads = []
    failures = []
    for session in sessions:
        requested_at = time.monotonic()
        try:
            data = session.full_account()
        except Exception as exc:  # noqa: BLE001 - reported once the rest are in
            failures.append((session, exc))
            continue
        positions = data.get("positions") or []
        parsed = [
            _SimplePosition(symbol=p.get("symbol", ""), size=float(p.get("size", 0.0)))
            for p in positions
            if p.get("symbol")
        ]
        reads.append((session, parsed, requested_at))
    return reads, failures


def _apply(session: AccountSession, parsed: list, requested_at: float, book: PositionBook) -> None:
    # `apply_read`, not `apply_snapshot`: the answer is ~320ms old by the time
    # it lands, and a fill that reached us over the stream meanwhile is newer
    # than it. Overwriting that fill is how the reconciler came to hedge the
    # same exposure twice.
    # A socket known to be running behind, or down, has nothing newer to
    # protect -- and a read is all the book has for its accounts meanwhile.
    lagging = time.monotonic() < session.stream_lagging_until
    down = not session.dry_run and not session.is_connected
    skipped = book.apply_read(
        session.pubkey, parsed, requested_at, force=lagging or down
    )
    if parsed:
        summary = " ".join(f"{p.symbol}={p.size:+.8f}" for p in parsed)
        log.info("%s positions: %s", session.name, summary)
    else:
        log.info("%s has no open positions", session.name)
    if skipped:
        log.debug(
            "%s: kept the stream's newer %s over the HTTP read",
            session.name, ", ".join(sorted(skipped)),
        )


class _SimplePosition:
    """Minimal position shape accepted by `PositionBook.apply_snapshot`."""

    __slots__ = ("symbol", "size")

    def __init__(self, symbol: str, size: float):
        self.symbol = symbol
        self.size = size


async def cancel_all_orders(
    sessions: Sequence[AccountSession],
    symbols: Sequence[str],
    *,
    concurrently: bool = False,
    retry_delay_s: float = 0.5,
) -> list[tuple[AccountSession, BaseException]]:
    """Cancel every order these accounts have working in `symbols`.

    Used on startup, on every ending of a run, and before the liquidation
    guard's closes. Orders left over from a previous run cannot be matched to
    the current plan with confidence, and an unknown resting order is an
    unhedged fill waiting to happen.

    Returns the accounts it could not cancel on, each with why, after one more
    try. It used to return nothing and log every failure as a warning, so no
    caller could tell, and their "COULD NOT CANCEL -- cancel them by hand" line
    could never fire: an emergency stop flattened beside orders still working,
    and a restart forgot the ids of orders it had failed to pull.

    A rejection is a failure too. It was read as "nothing to cancel" and logged
    at debug, but nothing says that is what it means: the SDK raises
    `OrderRejected` for a refused transaction (signature, rate limit) and for
    an action marked rejected, and either way the orders are where they were.
    The status a cancel-all has of its own, `cancelAllRejected`, is one the SDK
    does not count as an error: if that is how "nothing to cancel" comes back,
    it returns normally and never reaches here, and if it comes back some other
    way, it cannot be told from a refusal here and is taken as one.

    `concurrently` sends every account's cancel at once, for a caller that is
    waiting on all of them before it can act -- the liquidation guard's closes.
    """

    async def cancel(session: AccountSession) -> tuple[AccountSession, BaseException] | None:
        for attempt in (1, 2):
            try:
                await session.cancel_all(symbols)
            except Exception as exc:  # noqa: BLE001 - returned to the caller
                what = "refused" if isinstance(exc, OrderRejected) else "failed"
                if attempt == 1:
                    log.warning(
                        "%s: cancel-all %s (%s) -- trying once more",
                        session.name, what, describe(exc),
                    )
                    await asyncio.sleep(retry_delay_s)
                    continue
                log.error(
                    "%s: cancel-all %s again: %s", session.name, what, describe(exc)
                )
                return session, exc
            log.info("%s: cancelled all orders in %s", session.name, ", ".join(symbols))
            return None
        return None

    if concurrently:
        results = await asyncio.gather(*(cancel(session) for session in sessions))
    else:
        results = [await cancel(session) for session in sessions]
    return [failure for failure in results if failure is not None]


async def reconcile_net(
    hedger: Hedger,
    roles: Sequence[LegRoles],
    feed: MarketFeed,
) -> list[str]:
    """Re-run the hedge rule for each leg, correcting any drift.

    This is the same operation the fill handler performs, run once at startup
    to correct exposure inherited from a previous process.

    Only recovery still calls it, and it goes straight to the hedger: a
    correction sent from here does not pull our own resting orders out of its
    path first, which the strategy's own reconcile pass does. Recovery
    cancels every order just before calling it, so there is nothing in the
    way there -- but this should go once recovery uses the strategy's pass.
    """
    corrections: list[str] = []
    for leg in roles:
        result = await hedger.hedge(leg, mark_price=feed.reference_price(leg.symbol))
        if result.acted:
            corrections.append(
                f"{leg.symbol} {'BUY' if result.is_buy else 'SELL'} {result.hedged_size:.8f} "
                f"(net was {result.net_before:+.8f})"
            )
    return corrections


async def _read_what_can_be_read(
    sessions: dict[str, AccountSession], book: PositionBook
) -> set[str]:
    """Re-read positions for a flatten, carrying on past accounts that fail.

    A flatten used to stop at the first failed read: one 429 on one account
    abandoned the rest of an emergency stop, possibly after some closes had
    gone out -- one side of a pair closed and the other left open. The reads
    that worked are applied either way; an account whose read failed is closed
    from the last position known for it. Every close is reduce-only, so a
    stale size can come up short or be refused, never open anything, and the
    next pass reads again.

    Returns the pubkeys whose read failed.
    """
    reads, failures = await asyncio.to_thread(_read_all, list(sessions.values()))
    for session, parsed, requested_at in reads:
        _apply(session, parsed, requested_at, book)
    if failures:
        log.error(
            "flatten: could not re-read %s (%s) -- closing from the last known "
            "positions for those",
            ", ".join(s.name for s, _ in failures), describe(failures[0][1]),
        )
    return {s.pubkey for s, _ in failures}


class _Close:
    """A close that was answered, and the position it should leave."""

    __slots__ = ("session", "symbol", "expected", "lot")

    def __init__(self, session: AccountSession, symbol: str, expected: float, lot: float):
        self.session = session
        self.symbol = symbol
        self.expected = expected
        self.lot = lot

    def shows_in(self, book: PositionBook) -> bool:
        held = abs(book.effective(self.session.pubkey, self.symbol))
        return held <= self.expected + self.lot / 2


async def _read_until_closed(
    sessions: dict[str, AccountSession], book: PositionBook, closed: list[_Close]
) -> None:
    """Re-read until every answered close shows, or `FLATTEN_SETTLE_S` passes.

    Every read here begins after the closes were answered, so the next pass
    is sized from one that can include them. It used to sleep a second and
    read once. The exchange's HTTP answer can trail its own stream, and a read
    still showing a close that had gone through sized a second one for it --
    refused as reduce-only and counted toward the reject streak, in the middle
    of an emergency stop -- while a close that showed at once waited out the
    second anyway.

    `sessions` are the accounts a close went to, answered or not; the others
    are where the last read left them. An account whose read fails is not
    waited for: no read is going to show its close, and the next pass closes
    it from the last position known.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + FLATTEN_SETTLE_S
    while True:
        unreadable = await _read_what_can_be_read(sessions, book)
        waiting = [
            c for c in closed
            if c.session.pubkey not in unreadable and not c.shows_in(book)
        ]
        if not waiting:
            return
        if loop.time() >= deadline:
            log.warning(
                "flatten: %s not yet showing in a read after %.0fs -- going on",
                ", ".join(f"{c.session.name} {c.symbol}" for c in waiting),
                FLATTEN_SETTLE_S,
            )
            return
        await asyncio.sleep(FLATTEN_READ_INTERVAL_S)


def _report_dust(
    what: str,
    sessions: dict[str, AccountSession],
    book: PositionBook,
    feed: MarketFeed,
    symbols: Sequence[str],
) -> None:
    """Name what was left because it is under the market's minimum order.

    Whole lots can still be dust: ETH takes a lot of forty cents and refuses
    any order under $50. "All closed" is true of what can be closed, and the
    rest is said rather than left for the operator to find.
    """
    dust = [
        f"{session.name} {symbol}={book.effective(session.pubkey, symbol):+.8f}"
        for session in sessions.values()
        for symbol in symbols
        if symbol in feed.specs
        and abs(book.effective(session.pubkey, symbol)) >= feed.specs[symbol].lot_size
    ]
    if dust:
        log.warning(
            "%s: left under the market's minimum order, which the exchange "
            "will not take: %s", what, ", ".join(dust),
        )


async def flatten(
    sessions: dict[str, AccountSession],
    book: PositionBook,
    feed: MarketFeed,
    symbols: Sequence[str],
    max_passes: int = 3,
) -> bool:
    """Market-close every strategy position on both accounts. True when nothing
    an order could still close is left.

    Reduce-only throughout, so a stale position reading can never flip an
    account into a new position in the opposite direction. Runs a few passes
    because a close can partially fill; positions are re-read from HTTP between
    passes rather than trusted from the local book, and each pass is sized from
    a read that began after the previous pass's closes were answered.
    """
    # Off the loop: this runs inside a live strategy (a group's residual
    # sweep, the emergency stop), and a blocking read here froze every other
    # group's hedges for a round trip per account.
    await _read_what_can_be_read(sessions, book)
    for attempt in range(1, max_passes + 1):
        outstanding = []
        for session in sessions.values():
            for symbol in symbols:
                # Effective, not authoritative: a close that filled while the
                # read above was in flight is an overlay the read could not
                # see. Sized off the read alone, the same close went out
                # again -- refused as reduce-only, and counted toward the
                # reject streak, in the middle of an emergency stop.
                size = book.effective(session.pubkey, symbol)
                spec = feed.specs.get(symbol)
                if spec is None:
                    continue
                # Dust under the market's minimum is not sent: the exchange
                # refuses it, and every refusal counts toward the reject
                # streak in the middle of an emergency stop.
                rounded = tradeable_size(spec, abs(size), feed.reference_price(symbol))
                if rounded:
                    outstanding.append((session, symbol, size, rounded))

        if not outstanding:
            log.info("flatten: all strategy positions are closed")
            _report_dust("flatten", sessions, book, feed, symbols)
            return True

        log.info(
            "flatten pass %d/%d: closing %d position(s)",
            attempt,
            max_passes,
            len(outstanding),
        )
        closed: list[_Close] = []
        touched: dict[str, AccountSession] = {}
        failed = False
        for session, symbol, size, rounded in outstanding:
            # A long is closed by selling, a short by buying.
            is_buy = size < 0
            touched[session.pubkey] = session
            try:
                await session.close_market(symbol, is_buy, rounded)
                log.info(
                    "flatten: %s %s %.8f on %s",
                    "BUY" if is_buy else "SELL",
                    symbol,
                    rounded,
                    session.name,
                )
                closed.append(
                    _Close(session, symbol, abs(size) - rounded, feed.specs[symbol].lot_size)
                )
            except Exception as exc:  # noqa: BLE001 - the next close still goes
                failed = True
                log.error(
                    "flatten: failed to close %s on %s: %s",
                    symbol, session.name, describe(exc),
                )

        if failed:
            await asyncio.sleep(FLATTEN_RETRY_PAUSE_S)
        await _read_until_closed(touched, book, closed)

    leftovers = [
        f"{session.name} {symbol}={book.effective(session.pubkey, symbol):+.8f}"
        for session in sessions.values()
        for symbol in symbols
        if symbol in feed.specs
        and abs(book.effective(session.pubkey, symbol)) >= feed.specs[symbol].lot_size
    ]
    if leftovers:
        log.error(
            "flatten did not fully close after %d passes -- MANUAL ACTION REQUIRED: %s",
            max_passes,
            ", ".join(leftovers),
            extra={"alert": True},
        )
    return not any(
        tradeable_size(
            feed.specs[symbol], abs(book.effective(session.pubkey, symbol)), feed.reference_price(symbol)
        )
        for session in sessions.values() for symbol in symbols if symbol in feed.specs
    )


# How far past the market's minimum a dust position is grown before it is
# closed. The close goes out a moment after the growing order, at whatever the
# price is then; at exactly the minimum, a tick down would leave the close
# under it and refused, with the position now a dollar larger than before.
DUST_SWEEP_MARGIN = 1.5


async def sweep_dust(
    sessions: dict[str, AccountSession],
    book: PositionBook,
    feed: MarketFeed,
    symbols: Sequence[str],
) -> list[str]:
    """Close positions too small for the exchange to take an order for.

    A remainder under the market's minimum order -- $0.68 of BTC against a $1
    floor, left by rounding over many hedges -- cannot be closed by any order
    of its own size, so Close All reported every account flat and left it
    there. It is grown instead, by a market order the same way of half again
    the minimum, and the whole of it is then closed reduce-only in one order
    the exchange will take. Two trades of about a dollar each; the fee is a
    fraction of a cent.

    For Close All, which an operator runs on purpose to be flat, and for a
    cycle's exit, whose accounts go on to trade the same market. Not for
    the emergency stop: growing a position while something is wrong is not
    what that is for, and it leaves dust as it always has.

    Positions large enough to close are left alone -- that is `flatten`'s job.
    Returns what is still open afterwards, for the caller to say.
    """
    await _read_what_can_be_read(sessions, book)
    swept: list[_Close] = []
    touched: dict[str, AccountSession] = {}
    for session in sessions.values():
        for symbol in symbols:
            spec = feed.specs.get(symbol)
            if spec is None:
                continue
            size = book.effective(session.pubkey, symbol)
            if abs(size) < spec.lot_size:
                continue
            price = feed.reference_price(symbol)
            if not price or tradeable_size(spec, abs(size), price):
                continue
            grow = round_size(min_order_size(spec, price) * DUST_SWEEP_MARGIN, spec)
            grows_long = size > 0
            total = round_size(abs(size) + grow, spec)
            touched[session.pubkey] = session
            try:
                await session.market(symbol, grows_long, grow)
            except Exception as exc:  # noqa: BLE001 - nothing was added, so nothing is open
                log.error(
                    "dust sweep: could not grow %s %+.8f on %s: %s -- left as it was",
                    symbol, size, session.name, describe(exc),
                )
                continue
            try:
                await session.close_market(symbol, not grows_long, total)
            except Exception as exc:  # noqa: BLE001 - said loudly below
                log.error(
                    "dust sweep: grew %s on %s to %+.8f but could not close it: %s "
                    "-- MANUAL ACTION REQUIRED: run Close All again",
                    symbol, session.name, size + (grow if grows_long else -grow),
                    describe(exc), extra={"alert": True},
                )
                continue
            log.info(
                "dust sweep: %s %s %+.8f -- grew by %.8f, closed %.8f",
                session.name, symbol, size, grow, total,
            )
            swept.append(_Close(session, symbol, 0.0, spec.lot_size))
    if touched:
        await _read_until_closed(touched, book, swept)
    return [
        f"{session.name} {symbol}={book.effective(session.pubkey, symbol):+.8f}"
        for session in sessions.values()
        for symbol in symbols
        if symbol in feed.specs
        and abs(book.effective(session.pubkey, symbol)) >= feed.specs[symbol].lot_size
    ]


async def flatten_limit(
    sessions: dict[str, AccountSession],
    book: PositionBook,
    feed: MarketFeed,
    symbols: Sequence[str],
    *,
    improve_ticks: int = 1,
    timeout_s: float = 300.0,
    interval_s: float = 1.0,
) -> bool:
    """Close every strategy position with resting limit orders. True if flat.

    The patient half of `flatten`. A market close pays the spread and the taker
    fee on every unit; a limit close pays neither, at the cost of waiting and of
    possibly not finishing at all. Which of those an operator wants is not
    something this can decide, so both are offered and this one reports honestly
    when it runs out of time.

    The order is posted at the front of the book -- `improve_ticks` inside the
    touch -- and re-priced whenever the touch moves, which is the same rule the
    chaser uses once it has committed to filling. It never crosses, so the fill
    stays on the maker side.

    Reduce-only throughout, like `flatten`: a stale position reading can then
    never flip an account into a new position facing the other way.

    Positions are re-read from HTTP each pass rather than trusted from the local
    book, and the read is offloaded to a thread -- this loops for minutes with a
    live WebSocket behind it, and blocking the loop would stop the very book
    updates the re-pricing depends on.
    """
    from .marketdata import chase_price

    deadline = asyncio.get_running_loop().time() + timeout_s
    resting: dict[tuple[str, str], str] = {}

    async def pull_all() -> None:
        for (pubkey, symbol), oid in list(resting.items()):
            session = sessions.get(pubkey)
            if session is None:
                continue
            try:
                await session.cancel(symbol, oid)
            except Exception as exc:  # noqa: BLE001 - usually already filled
                log.debug("limit close: cancel of %s failed: %s", oid[:8], describe(exc))
        resting.clear()

    try:
        while True:
            await sync_positions(list(sessions.values()), book)

            outstanding = []
            for session in sessions.values():
                for symbol in symbols:
                    spec = feed.specs.get(symbol)
                    if spec is None:
                        continue
                    size = book.effective(session.pubkey, symbol)
                    # Dust under the minimum is left, as in `flatten`: an
                    # order for it would be refused on every pass until the
                    # close ran out of time.
                    rounded = tradeable_size(
                        spec, abs(size), feed.reference_price(symbol)
                    )
                    if rounded:
                        outstanding.append((session, symbol, size, rounded, spec))

            if not outstanding:
                log.info("limit close: all strategy positions are closed")
                _report_dust("limit close", sessions, book, feed, symbols)
                return True

            if asyncio.get_running_loop().time() >= deadline:
                break

            for session, symbol, size, rounded, spec in outstanding:
                # A long is closed by selling, a short by buying.
                is_buy = size < 0
                quote = feed.quote(symbol)
                target = chase_price(
                    best_bid=quote.best_bid,
                    best_ask=quote.best_ask,
                    mark_price=quote.mark_price,
                    is_buy=is_buy,
                    offset_bps=0.0,
                    spec=spec,
                    improve_ticks=improve_ticks,
                )
                if target is None:
                    log.warning("limit close: no price for %s yet", symbol)
                    continue

                key = (session.pubkey, symbol)
                current = resting.get(key)
                if current is not None:
                    order = session.client.get_order_map().get(current)
                    # Already the touch counts as in place: `target` steps past
                    # the best price on our side, and when that best price is
                    # this order, chasing it walked the close across the spread
                    # one tick per pass.
                    own_touch = quote.best_bid if is_buy else quote.best_ask
                    if (
                        order is not None
                        and order.price in (target, own_touch)
                        and order.size >= rounded
                    ):
                        continue

                try:
                    oid, _ = await session.place_limit(
                        symbol=symbol,
                        is_buy=is_buy,
                        price=target,
                        size=rounded,
                        reduce_only=True,
                        cancel_oid=current,
                    )
                except Exception as exc:  # noqa: BLE001 - retried on the next pass
                    log.warning(
                        "limit close: could not place %s on %s: %s",
                        symbol, session.name, describe(exc),
                    )
                    continue

                resting[key] = oid
                log.info(
                    "limit close: %s %s %.8f @ %.8f on %s",
                    "BUY" if is_buy else "SELL", symbol, rounded, target, session.name,
                )

            await asyncio.sleep(interval_s)
    finally:
        # Reached on every exit, including Ctrl+C. An interrupted limit close
        # that left its orders resting would be the worst of both worlds:
        # reduce-only orders on the book, with nothing left watching to re-price
        # them or hedge what they fill. The menu promises Ctrl+C pulls them;
        # this is what makes that true.
        await pull_all()

    leftovers = [
        f"{session.name} {symbol}={book.effective(session.pubkey, symbol):+.8f}"
        for session in sessions.values()
        for symbol in symbols
        if symbol in feed.specs
        and abs(book.effective(session.pubkey, symbol)) >= feed.specs[symbol].lot_size
    ]
    log.warning(
        "limit close: gave up after %.0f minutes with %s still open. Orders are "
        "cancelled; close at market if you need it done now.",
        timeout_s / 60, ", ".join(leftovers) or "nothing",
        extra={"alert": True},
    )
    return False


# -- closing by the book ----------------------------------------------------
#
# The third close, between the other two. `flatten` sends market orders: done
# in seconds, but a large position walks the book and pays whatever is there.
# `flatten_limit` rests at the touch and pays no taker fee, but each side of a
# pair fills on its own, and the pair is one-sided in between. This one closes
# the way a delta-neutral group exits at the end of its hold: it waits for the
# spread to come inside `taking.max_spread_bps`, takes IOC slices sized to the
# depth within `taking.max_slippage_bps`, and closes the other account's side
# of each slice at once, so a hedged pair stays hedged all the way down.


def pair_positions(held: dict[str, float]) -> tuple[list[tuple[str, str, float]], dict[str, float]]:
    """Match one market's longs against its shorts, largest first.

    `held` is account -> signed size. Returns ([(long, short, size)], what is
    left over per account), the size the smaller of the two. Greedy: two
    accounts holding the two halves of one group pair with each other, which
    is what a delta-neutral run leaves; anything else pairs as well as it can
    and the rest is closed on its own.
    """
    longs = sorted(((k, v) for k, v in held.items() if v > 0), key=lambda kv: -kv[1])
    shorts = sorted(((k, -v) for k, v in held.items() if v < 0), key=lambda kv: -kv[1])
    left = {k: abs(v) for k, v in held.items() if v}
    pairs: list[tuple[str, str, float]] = []
    i = j = 0
    while i < len(longs) and j < len(shorts):
        long_key, short_key = longs[i][0], shorts[j][0]
        size = min(left[long_key], left[short_key])
        pairs.append((long_key, short_key, size))
        left[long_key] -= size
        left[short_key] -= size
        if left[long_key] <= 0:
            i += 1
        if left[short_key] <= 0:
            j += 1
    sign = {k: (1.0 if v > 0 else -1.0) for k, v in held.items() if v}
    leftover = {k: sign[k] * v for k, v in left.items() if v > 0}
    return pairs, leftover


async def _await_change(
    session: AccountSession, symbol: str, book: PositionBook, before: float, wait_s: float
) -> None:
    """Re-read `session` until its `symbol` position moves off `before`.

    A slice or a hedge sized from a read that does not show the last one yet
    would be sent twice. Gives up after `wait_s`: an IOC that found nothing
    changes nothing, and the next read is the truth either way.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + wait_s
    while True:
        await _read_what_can_be_read({session.pubkey: session}, book)
        if book.effective(session.pubkey, symbol) != before or loop.time() >= deadline:
            return
        await asyncio.sleep(FLATTEN_READ_INTERVAL_S)


# How long past its deadline a close by book goes on asking for the positions
# it needs to hedge its last slice.
READ_GRACE_S = 120.0


class _BookCloser:
    """One `flatten_by_book` call: its settings, its deadline, its log."""

    def __init__(self, sessions, book, feed, settings, max_net_exposure_usd, deadline):
        self.sessions = sessions
        self.book = book
        self.feed = feed
        self.settings = settings
        self.max_net_exposure_usd = max_net_exposure_usd
        self.deadline = deadline
        self._said: dict[str, tuple[str, float]] = {}

    def _wait(self, key: str, reason: str) -> None:
        now = time.monotonic()
        kind = re.sub(r"[0-9][0-9.]*", "#", reason)
        said = self._said.get(key)
        if said is None or said[0] != kind or now - said[1] >= SAY_AGAIN_S:
            self._said[key] = (kind, now)
            log.info("close by book %s: waiting -- %s", key, reason)

    def _plan(self, key: str, symbol: str, opener_buys: bool, remaining: float):
        """The next slice, or None after saying why there is none yet."""
        spec = self.feed.specs[symbol]
        quote = self.feed.quote(symbol)
        if quote.age_s > 15.0 or self.feed.book_age_s(symbol) > 15.0:
            self._wait(key, "no fresh order book")
            return None
        if not quote.best_bid or not quote.best_ask:
            self._wait(key, "no usable order book")
            return None
        cap = remaining
        if self.max_net_exposure_usd is not None:
            price = max(quote.best_bid, quote.best_ask)
            cap = min(cap, self.max_net_exposure_usd * SLICE_SHARE_OF_EXPOSURE / price)
        plan = plan_slice(
            opener_buys=opener_buys,
            bids=self.feed.levels(symbol, True, self.settings.levels),
            asks=self.feed.levels(symbol, False, self.settings.levels),
            spec=spec, remaining=remaining, cap=cap, settings=self.settings,
        )
        if isinstance(plan, Wait):
            self._wait(key, plan.reason)
            return None
        return plan

    async def _slice(self, session: AccountSession, symbol: str, is_buy: bool, plan) -> None:
        """Send one reduce-only IOC slice and wait for a read to show it."""
        before = self.book.effective(session.pubkey, symbol)
        log.info(
            "close by book: %s %s %.8f %s IOC<=%.8f  spread %.2fbps, depth %.8f/%.8f",
            session.name, "BUY" if is_buy else "SELL", plan.size, symbol,
            plan.limit_price, plan.spread_bps, plan.open_depth, plan.hedge_depth,
        )
        wait = self.settings.fill_wait_s
        try:
            responses = await session.take(
                symbol, is_buy, plan.limit_price, plan.size, reduce_only=True,
            )
            if not any(r.status in FILLED_STATUSES for r in responses):
                wait = min(wait, NO_FILL_GRACE_S)
        except OrderRejected as exc:
            log.warning("close by book: %s %s slice refused: %s", session.name, symbol, describe(exc))
            wait = 0.0
        except Exception as exc:  # noqa: BLE001 - no answer: it may have filled
            # The read below is what says, and the hedge goes from it.
            log.error("close by book: %s %s slice got no answer: %s",
                      session.name, symbol, describe(exc))
        await _await_change(session, symbol, self.book, before, wait)

    async def close_pair(self, symbol: str, long: AccountSession, short: AccountSession) -> bool:
        """Close `long` against `short` in `symbol`, hedged slice by slice."""
        key = f"{symbol} {long.name}/{short.name}"
        spec = self.feed.specs[symbol]
        loop = asyncio.get_running_loop()
        pair = {long.pubkey: long, short.pubkey: short}
        await _read_what_can_be_read(pair, self.book)
        start_net = (self.book.effective(long.pubkey, symbol)
                     + self.book.effective(short.pubkey, symbol))
        fresh = True
        while True:
            if not fresh and await _read_what_can_be_read(pair, self.book):
                # Both, or nothing more goes out: a slice that filled unseen
                # was followed by the next one, and never by its hedge.
                if loop.time() >= self.deadline + READ_GRACE_S:
                    log.critical(
                        "close by book: %s: positions cannot be read, so its last slice may "
                        "be unhedged -- MANUAL ACTION REQUIRED: check both accounts", key,
                        extra={"alert": True},
                    )
                    return False
                await asyncio.sleep(FLATTEN_RETRY_PAUSE_S)
                continue
            fresh = True
            held_long = self.book.effective(long.pubkey, symbol)
            held_short = self.book.effective(short.pubkey, symbol)
            floor = min_order_size(spec, self.feed.reference_price(symbol))

            # The hedge first: whatever the last slice closed on one account
            # is closed on the other before anything else goes out.
            drift = (held_long + held_short) - start_net
            hedge = round_size(abs(drift), spec)
            if hedge >= floor:
                hedger, is_buy, before = (
                    (short, True, held_short) if drift < 0 else (long, False, held_long)
                )
                log.info("close by book: hedge %s %s %.8f %s at market",
                         hedger.name, "BUY" if is_buy else "SELL", hedge, symbol)
                try:
                    await hedger.hedge_market(symbol, is_buy, hedge, reduce_only=True)
                except Exception as exc:  # noqa: BLE001 - retried from a fresh read
                    # Not given up on, and not stopped for the deadline: a
                    # slice that filled is one-sided until this lands.
                    log.error("close by book: hedge on %s %s failed: %s -- retrying",
                              hedger.name, symbol, describe(exc))
                    await asyncio.sleep(FLATTEN_RETRY_PAUSE_S)
                await _await_change(hedger, symbol, self.book, before, FLATTEN_SETTLE_S)
                fresh = False
                continue

            # Checked only once the pair is hedged: running out of time
            # leaves it open, never one-sided.
            if loop.time() >= self.deadline:
                return False
            remaining = round_size(min(max(held_long, 0.0), max(-held_short, 0.0)), spec)
            if remaining < floor:
                return True
            plan = self._plan(key, symbol, False, remaining)
            if plan is None:
                await asyncio.sleep(self.settings.poll_interval_s)
                continue
            await self._slice(long, symbol, False, plan)
            fresh = False

    async def close_one(self, symbol: str, session: AccountSession) -> bool:
        """Close what `session` holds in `symbol` with nothing to hedge it."""
        key = f"{symbol} {session.name}"
        spec = self.feed.specs[symbol]
        loop = asyncio.get_running_loop()
        fresh = False
        while True:
            if loop.time() >= self.deadline:
                return False
            if not fresh:
                await _read_what_can_be_read({session.pubkey: session}, self.book)
            fresh = True
            held = self.book.effective(session.pubkey, symbol)
            remaining = round_size(abs(held), spec)
            if remaining < min_order_size(spec, self.feed.reference_price(symbol)):
                return True
            plan = self._plan(key, symbol, held < 0, remaining)
            if plan is None:
                await asyncio.sleep(self.settings.poll_interval_s)
                continue
            await self._slice(session, symbol, held < 0, plan)
            fresh = False


async def flatten_by_book(
    sessions: dict[str, AccountSession],
    book: PositionBook,
    feed: MarketFeed,
    symbols: Sequence[str],
    *,
    settings: TakerConfig,
    max_net_exposure_usd: float | None = None,
    timeout_s: float = 900.0,
    dry_run: bool = False,
) -> bool:
    """Close every strategy position by the book. True if flat.

    Each market's longs are matched against its shorts across accounts
    (`pair_positions`). A pair is closed in reduce-only IOC slices on the long
    side, each the size `taking` allows -- never while the spread is wider
    than `max_spread_bps`, never past `max_slippage_bps`, never more than
    `depth_fraction` of the thinner side, nor more than
    `SLICE_SHARE_OF_EXPOSURE` of `max_net_exposure_usd` -- and every fill is
    matched at once by a reduce-only market order on the short side. What
    has no partner is closed after the pairs, in the same slices, alone.

    Gives up at `timeout_s`, False, with what is left in the log: a market
    that stays wide is a market this will not close, and closing it anyway is
    the market close's job, not this one's.
    """
    await _read_what_can_be_read(sessions, book)
    pairs: list[tuple[str, str, str, float]] = []
    alone: list[tuple[str, str, float]] = []
    for symbol in symbols:
        if symbol not in feed.specs:
            continue
        held = {
            pubkey: book.effective(pubkey, symbol) for pubkey in sessions
            if book.effective(pubkey, symbol)
        }
        matched, leftover = pair_positions(held)
        pairs += [(symbol, a, b, size) for a, b, size in matched]
        alone += [(symbol, k, size) for k, size in leftover.items()]
    if not pairs and not alone:
        log.info("close by book: nothing open")
        return True

    for symbol, a, b, size in pairs:
        log.info("close by book: %s %s long / %s short, %.8f hedged",
                 symbol, sessions[a].name, sessions[b].name, size)
    for symbol, k, size in alone:
        log.info("close by book: %s %s %+.8f with nothing to hedge it",
                 symbol, sessions[k].name, size)
    if dry_run:
        log.info("close by book: dry run -- nothing sent")
        return True

    deadline = asyncio.get_running_loop().time() + timeout_s
    closer = _BookCloser(sessions, book, feed, settings, max_net_exposure_usd, deadline)
    done = True
    # The largest first: if time runs out, it runs out on the small ones.
    price = feed.reference_price
    for symbol, a, b, _size in sorted(pairs, key=lambda p: -p[3] * price(p[0])):
        done = await closer.close_pair(symbol, sessions[a], sessions[b]) and done
    for symbol, k, _size in alone:
        done = await closer.close_one(symbol, sessions[k]) and done

    if not done:
        await _read_what_can_be_read(sessions, book)
        left = [
            f"{session.name} {symbol}={book.effective(session.pubkey, symbol):+.8f}"
            for session in sessions.values() for symbol in symbols
            if symbol in feed.specs
            and abs(book.effective(session.pubkey, symbol)) >= feed.specs[symbol].lot_size
        ]
        log.warning(
            "close by book: out of time after %.0f min with %s still open -- "
            "run it again, or close at market", timeout_s / 60, ", ".join(left) or "nothing",
        )
    return done
