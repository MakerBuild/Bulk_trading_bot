"""An exit whose hedge side has closed more than its maker.

A live exit stood still for 22 minutes, one account having closed more than the
other, until it was stopped by hand. Two faults, one after the other:

1. The maker's socket was running behind. The hedge filled, and its fill sat
   on the book as an overlay, which lives two seconds: the position update that
   would have made it permanent is ignored on a lagging socket. It lapsed
   before the next read, and the reconciler sent the same hedge again.
2. That left the hedger's short smaller than the maker's long. The hedge rule
   answered with a reduce-only SELL on the account that was short, which the
   exchange takes and does not fill -- 398 times -- and the exit waited for it.
"""

import asyncio
import time
import types

import pytest

from bulkdn.accounts import OrderRejected
from bulkdn.chaser import ChaseParams
from bulkdn.config import TakerConfig
from bulkdn.feed import Quote
from bulkdn.hedger import Hedger, LegRoles
from bulkdn.marketdata import MarketSpec
from bulkdn.pairing import Group
from bulkdn.positions import PositionBook
from bulkdn.state import Phase
from bulkdn.taking import TakerExecutor
from strategy_double import bare_strategy

BTC = "BTC-USD"
SPEC = MarketSpec(symbol=BTC, tick_size=0.5, lot_size=0.001, min_notional=10.0)
PRICE = 100_000.25
MAKER, HEDGER = "m1s1", "m1"
KEY = "g1:BTC-USD"
EXIT = LegRoles(BTC, maker=MAKER, taker=HEDGER, maker_is_buy=False, reduce_only=True, id=KEY)
OPEN = LegRoles(BTC, maker=MAKER, taker=HEDGER, maker_is_buy=True, reduce_only=False, id=KEY)

NARROW = ([(100_000.0, 5.0)], [(100_000.5, 5.0)])
WIDE = ([(99_900.0, 5.0)], [(100_100.0, 5.0)])


class Exchange:
    """Holds the positions, and clips a reduce-only order as the real one does."""

    def __init__(self, **held):
        self.held = dict(held)
        self.orders = []

    def fill(self, pubkey, is_buy, size, reduce_only):
        self.orders.append((pubkey, is_buy, round(size, 6), reduce_only))
        held = self.held.get(pubkey, 0.0)
        if reduce_only:
            size = min(size, max(0.0, -held if is_buy else held))
        self.held[pubkey] = held + (size if is_buy else -size)
        return size


class Session:
    dry_run = True

    def __init__(self, pubkey, exchange, on_fill):
        self.name = self.pubkey = pubkey
        self.exchange, self.on_fill = exchange, on_fill
        self.client = object()
        self.stream_lagging_until = 0.0
        self.closes, self.close_error = [], None

    def _trade(self, is_buy, size, reduce_only, hedge=False):
        filled = self.exchange.fill(self.pubkey, is_buy, size, reduce_only)
        if filled:
            self.on_fill(self, is_buy, filled, hedge)

    async def take(self, symbol, is_buy, price, size, reduce_only=False):
        self._trade(is_buy, size, reduce_only)
        return []

    async def hedge_market(self, symbol, is_buy, size, reduce_only=False):
        self._trade(is_buy, size, reduce_only, hedge=True)
        return False

    async def close_market(self, symbol, is_buy, size):
        self.closes.append((is_buy, round(size, 6)))
        if self.close_error is not None:
            raise self.close_error
        self._trade(is_buy, size, True)


class Feed:
    def __init__(self, bids, asks):
        self.specs = {BTC: SPEC}
        self.bids, self.asks = bids, asks

    def quote(self, symbol):
        return Quote(symbol, self.bids[0][0], self.asks[0][0], PRICE, age_s=0.0)

    def book_age_s(self, symbol):
        return 0.0

    def levels(self, symbol, is_buy, n):
        return (self.bids if is_buy else self.asks)[:n]

    def reference_price(self, symbol):
        return PRICE


def build(monkeypatch, book_sides, maker=0.5, hedger=-0.4):
    """A leg on its way out, its hedger 0.1 ahead of its maker."""
    exchange = Exchange(**{MAKER: maker, HEDGER: hedger})
    book = PositionBook(overlay_ttl_ms=60_000)
    book.set_authoritative(MAKER, BTC, maker)
    book.set_authoritative(HEDGER, BTC, hedger)
    s = bare_strategy()

    def on_fill(session, is_buy, size, hedge):
        book.apply_fill(session.pubkey, BTC, is_buy, size)
        if hedge:
            s.hedger.note_taker_fill(KEY, size if is_buy else -size)
        else:
            asyncio.get_running_loop().create_task(s._hedge_leg(s._roles_for_key(KEY)))

    sessions = {p: Session(p, exchange, on_fill) for p in (MAKER, HEDGER)}
    feed = Feed(*book_sides)
    s.sessions = sessions
    s.book, s.feed, s.symbols = book, feed, [BTC]
    s.hedger = Hedger(book=book, sessions=sessions, specs={BTC: SPEC}, in_flight_ttl_ms=60_000)
    s.chaser = TakerExecutor(
        sessions=sessions, feed=feed, book=book,
        params={BTC: ChaseParams(offset_bps=0, max_distance_bps=5, max_order_size=1.0)},
        settings=TakerConfig(slice_interval_s=0.0, poll_interval_s=0.01),
    )
    s.chaser.attach(
        is_neutral=lambda roles: s._leg_is_neutral(roles.key),
        waiting_on_a_read=s._waiting_on_a_read, mark_unread=s._mark_unread,
    )
    s._groups[KEY] = Group(
        BTC, maker=MAKER, takers=(HEDGER,), shares=(1.0,), maker_is_buy=True
    )
    leg = s.state.leg(KEY)
    leg.phase = Phase.EXIT
    leg.target_size = maker

    async def no_read(*args, **kwargs):
        return None

    monkeypatch.setattr(s, "_sync_positions", no_read)
    monkeypatch.setattr(s, "_socket_trouble", lambda session: "")
    return s, exchange, sessions, leg


# -- the stuck exit -------------------------------------------------------------


async def test_an_exit_its_hedger_has_outrun_still_closes(monkeypatch):
    s, exchange, sessions, _leg = build(monkeypatch, NARROW)

    await asyncio.wait_for(s._leg_exit(KEY), timeout=10)
    await asyncio.sleep(0.05)

    assert exchange.held[MAKER] == pytest.approx(0.0, abs=1e-9)
    assert exchange.held[HEDGER] == pytest.approx(0.0, abs=1e-9)
    assert sessions[MAKER].closes == [(False, 0.1)], "only the surplus goes at market"
    assert not [o for o in exchange.orders if o[0] == HEDGER and not o[1]], (
        "a reduce-only sell was sent to an account that is short"
    )


async def test_the_surplus_does_not_wait_for_the_spread(monkeypatch):
    """The rest of the exit does. The surplus is one-sided until it is closed."""
    s, exchange, _sessions, leg = build(monkeypatch, WIDE)

    drive = asyncio.create_task(s._drive_leg(KEY, lambda: leg.complete, "exit"))
    await asyncio.sleep(0.2)
    s._stop.set()
    await asyncio.wait_for(drive, timeout=5)

    assert exchange.held == {MAKER: pytest.approx(0.4), HEDGER: pytest.approx(-0.4)}


async def test_a_refused_close_leaves_the_leg_to_its_ordinary_exit(monkeypatch):
    s, exchange, sessions, _leg = build(monkeypatch, NARROW)
    sessions[MAKER].close_error = OrderRejected("no")

    await asyncio.wait_for(s._leg_exit(KEY), timeout=10)
    await asyncio.sleep(0.05)

    assert exchange.held[MAKER] == pytest.approx(0.0, abs=1e-9)
    assert exchange.held[HEDGER] == pytest.approx(0.0, abs=1e-9)


# -- the rule itself -------------------------------------------------------------


def hedger_over(**held):
    book = PositionBook()
    for pubkey, size in held.items():
        book.set_authoritative(pubkey, BTC, size)
    return Hedger(book=book, sessions={}, specs={BTC: SPEC})


def test_an_ordinary_closing_hedge_is_still_the_hedgers():
    hedger = hedger_over(**{MAKER: 0.4, HEDGER: -0.5})
    assert not hedger.maker_must_close(EXIT)
    assert hedger.actionable_hedge(EXIT, PRICE) == pytest.approx(0.1)
    assert hedger.maker_surplus(EXIT, PRICE) == 0.0


def test_a_short_maker_is_the_mirror_image():
    hedger = hedger_over(**{MAKER: -0.5, HEDGER: 0.4})
    assert hedger.maker_must_close(EXIT)
    assert hedger.actionable_hedge(EXIT, PRICE) == 0.0
    assert hedger.maker_surplus(EXIT, PRICE) == pytest.approx(0.1)


def test_an_over_hedge_while_opening_is_traded_back_by_the_hedger():
    """Not reduce-only, so the hedger's order does fill."""
    hedger = hedger_over(**{MAKER: 0.5, HEDGER: -0.4})
    assert not hedger.maker_must_close(OPEN)
    assert hedger.actionable_hedge(OPEN, PRICE) == pytest.approx(0.1)


def test_a_surplus_is_not_reported_as_too_small_to_trade():
    hedger = hedger_over(**{MAKER: 0.5, HEDGER: -0.4})
    assert hedger.untradeable_residual(EXIT, PRICE) == 0.0


# -- the double hedge that led there ----------------------------------------------


def fill(is_buy, size, trade_id):
    from bulk_api.common.enums import Side

    return types.SimpleNamespace(
        symbol=BTC, side=Side.BUY if is_buy else Side.SELL, size=size,
        price=PRICE, timestamp=0, trade_id=trade_id,
    )


@pytest.mark.parametrize("lagging", [True, False])
async def test_a_fill_on_a_lagging_socket_waits_for_a_read(monkeypatch, lagging):
    s, _exchange, sessions, _leg = build(monkeypatch, NARROW, maker=0.4, hedger=-0.5)
    hedger = sessions[HEDGER]
    hedger.owns_this_update = lambda: True
    if lagging:
        hedger.stream_lagging_until = time.monotonic() + 30

    s._make_fill_handler(hedger)(fill(True, 0.1, "t1"))
    # Its overlay lapses, and no read has come since.
    s.book._overlays.clear()
    result = await s._hedge_leg(s._roles_for_key(KEY))

    if lagging:
        assert not result.acted, "the same hedge went out twice"
        assert result.skipped_reason == "waiting for a read"
    else:
        assert result.acted, "a socket keeping up is not held back"
