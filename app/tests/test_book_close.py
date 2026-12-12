"""Close all by the book: the way a delta-neutral group exits, on demand.

The market close walks the book; the limit close leaves each pair one-sided
while its two sides fill on their own. This one waits for the spread, takes
IOC slices sized to the depth, and hedges each on the other account at once
-- so what matters here is that every slice is hedged before the next goes
out, that nothing goes out while the market is wide, that a slice stays
under the one-sided limit, and that a timeout is reported, not hidden.
"""

import asyncio
import inspect

import pytest
from bulk_api.common import OrderStatus

from bulkdn import reconcile
from bulkdn.config import TakerConfig
from bulkdn.marketdata import MarketSpec
from bulkdn.positions import PositionBook
from bulkdn.reconcile import flatten_by_book, pair_positions

from test_telegram_control import Harness, button

BTC = "BTC-USD"
MASTER = "EXAMPLE-MASTER"
SUB1 = "EXAMPLE-SUB1"
SPEC = MarketSpec(BTC, tick_size=0.5, lot_size=0.001, min_notional=10.0)
TAKING = TakerConfig(
    max_spread_bps=3.0, max_slippage_bps=2.0, depth_fraction=0.5,
    poll_interval_s=0.001, fill_wait_s=0.05,
)
NARROW = ([(100_000.0, 0.2)], [(100_001.0, 0.2)])
WIDE = ([(100_000.0, 0.2)], [(100_100.0, 0.2)])


class Answer:
    def __init__(self, status):
        self.status = status


class FakeSession:
    """Fills what it is sent, `fill` of each IOC, all of each hedge."""

    def __init__(self, name, pubkey, book, log):
        self.name, self.pubkey, self.book, self.log = name, pubkey, book, log
        self.fill = 1.0

    def _trade(self, symbol, is_buy, size):
        held = self.book.authoritative(self.pubkey, symbol)
        size = min(size, abs(held))  # reduce-only
        self.book.set_authoritative(self.pubkey, symbol, held + (size if is_buy else -size))

    async def take(self, symbol, is_buy, price, size, reduce_only=False):
        self.log.append(("take", self.name, is_buy, size, reduce_only))
        filled = round(size * self.fill, 3)
        self._trade(symbol, is_buy, filled)
        return [Answer(OrderStatus.FILLED if filled else OrderStatus.CANCELLED)]

    async def hedge_market(self, symbol, is_buy, size, reduce_only=False):
        self.log.append(("hedge", self.name, is_buy, size, reduce_only))
        self._trade(symbol, is_buy, size)
        return False


class FakeQuote:
    def __init__(self, bid, ask):
        self.best_bid, self.best_ask = bid, ask
        self.mark_price = (bid + ask) / 2
        self.age_s = 0.0


class FakeFeed:
    def __init__(self, book=NARROW):
        self.specs = {BTC: SPEC}
        self.bids, self.asks = book

    def quote(self, symbol):
        return FakeQuote(self.bids[0][0], self.asks[0][0])

    def book_age_s(self, symbol):
        return 0.0

    def levels(self, symbol, is_buy, n):
        return list(self.bids if is_buy else self.asks)[:n]

    def reference_price(self, symbol):
        return (self.bids[0][0] + self.asks[0][0]) / 2


@pytest.fixture(autouse=True)
def no_http(monkeypatch):
    """Positions come from the fake book, not from the network."""
    async def read(sessions, book):
        return set()

    monkeypatch.setattr(reconcile, "_read_what_can_be_read", read)


def build(master=0.25, sub=-0.25, feed=None):
    book, log = PositionBook(), []
    sessions = {
        MASTER: FakeSession("master", MASTER, book, log),
        SUB1: FakeSession("sub1", SUB1, book, log),
    }
    book.set_authoritative(MASTER, BTC, master)
    book.set_authoritative(SUB1, BTC, sub)
    return sessions, book, feed or FakeFeed(), log


async def close(sessions, book, feed, **kwargs):
    kwargs.setdefault("settings", TAKING)
    kwargs.setdefault("timeout_s", 5.0)
    return await flatten_by_book(sessions, book, feed, [BTC], **kwargs)


# -- pairing -------------------------------------------------------------------


def test_a_long_and_a_short_pair_up():
    assert pair_positions({"a": 1.0, "b": -1.0}) == ([("a", "b", 1.0)], {})


def test_the_largest_pair_first_and_the_rest_is_left_alone():
    pairs, left = pair_positions({"a": 2.0, "b": -1.0, "c": -0.5})
    assert pairs == [("a", "b", 1.0), ("a", "c", 0.5)]
    assert left == {"a": pytest.approx(0.5)}


def test_one_side_alone_has_no_pair():
    assert pair_positions({"a": 1.0, "b": 0.0}) == ([], {"a": 1.0})
    assert pair_positions({"a": -1.0}) == ([], {"a": -1.0})


# -- closing a pair ------------------------------------------------------------


async def test_a_pair_closes_in_slices_each_hedged_before_the_next():
    sessions, book, feed, log = build()
    assert await close(sessions, book, feed)
    assert book.effective(MASTER, BTC) == 0 and book.effective(SUB1, BTC) == 0
    # Half the 0.2 on the thinner side: 0.1, 0.1, then the 0.05 left.
    assert [entry[0] for entry in log] == ["take", "hedge"] * 3
    assert [entry[3] for entry in log] == pytest.approx([0.1, 0.1, 0.1, 0.1, 0.05, 0.05])
    assert all(entry[4] for entry in log), "a close that could open"
    assert all(e[1] == "master" and not e[2] for e in log if e[0] == "take")
    assert all(e[1] == "sub1" and e[2] for e in log if e[0] == "hedge")


async def test_a_partial_fill_is_hedged_for_what_filled():
    sessions, book, feed, log = build(master=0.1, sub=-0.1)
    sessions[MASTER].fill = 0.5
    assert await close(sessions, book, feed)
    first_take, first_hedge = log[0], log[1]
    assert first_take[3] == pytest.approx(0.1) and first_hedge[3] == pytest.approx(0.05)


async def test_nothing_goes_out_while_the_spread_is_wide_and_it_says_it_ran_out():
    sessions, book, feed, log = build(feed=FakeFeed(WIDE))
    assert not await close(sessions, book, feed, timeout_s=0.05)
    assert log == []
    assert book.effective(MASTER, BTC) == 0.25


async def test_a_hedge_that_fails_is_sent_again_even_past_the_deadline(monkeypatch):
    monkeypatch.setattr(reconcile, "FLATTEN_RETRY_PAUSE_S", 0.0)
    sessions, book, feed, log = build(master=0.1, sub=-0.1)
    real = sessions[SUB1].hedge_market
    failures = []

    async def flaky(*args, **kwargs):
        if not failures:
            failures.append(1)
            await asyncio.sleep(0.06)  # past the deadline below
            raise TimeoutError("no answer")
        return await real(*args, **kwargs)

    sessions[SUB1].hedge_market = flaky
    await close(sessions, book, feed, timeout_s=0.05)
    assert failures, "the hedge was never tried"
    assert book.effective(MASTER, BTC) + book.effective(SUB1, BTC) == pytest.approx(0)


async def test_a_slice_stays_under_the_one_sided_limit():
    sessions, book, feed, log = build()
    assert await close(sessions, book, feed, max_net_exposure_usd=5_000)
    assert max(e[3] for e in log if e[0] == "take") * 100_001 <= 4_000


async def test_a_position_with_no_partner_is_closed_alone_without_a_hedge():
    sessions, book, feed, log = build(master=0.05, sub=0.0)
    assert await close(sessions, book, feed)
    assert book.effective(MASTER, BTC) == 0
    assert [entry[0] for entry in log] == ["take"]


async def test_a_dry_run_sends_nothing():
    sessions, book, feed, log = build()
    assert await close(sessions, book, feed, dry_run=True)
    assert log == [] and book.effective(MASTER, BTC) == 0.25


async def test_nothing_open_is_done_at_once():
    sessions, book, feed, log = build(master=0.0, sub=0.0)
    assert await close(sessions, book, feed)
    assert log == []


# -- Telegram ------------------------------------------------------------------


class BookHarness(Harness):
    async def flatten(self, config, dry_run, **kwargs):
        mode = "book" if kwargs.get("by_book") else "limit" if kwargs.get("limit") else "market"
        self.closes.append((dry_run, mode))
        self.timeouts = getattr(self, "timeouts", []) + [kwargs.get("timeout_s")]
        return 0


async def test_telegram_offers_both_closes_and_by_book_closes_by_book():
    h = BookHarness()
    ask = await h.say("🛑 Close all")
    assert button(ask, "✅ At market").startswith("close:")
    await h.c.press(button(ask, "📖 By book"))
    await h.settle()
    assert h.closes == [(False, "book")]
    assert "expired" in (await h.c.press(button(ask, "✅ At market"))).text


async def test_telegram_at_market_is_unchanged():
    h = BookHarness()
    ask = await h.say("🛑 Close all")
    await h.c.press(button(ask, "✅ At market"))
    await h.settle()
    assert h.closes == [(False, "market")]


async def test_telegram_limit_closes_with_resting_orders():
    from bulkdn import telegram_control
    h = BookHarness()
    ask = await h.say("🛑 Close all")
    await h.c.press(button(ask, "⏳ Limit"))
    await h.settle()
    assert h.closes == [(False, "limit")]
    assert h.timeouts == [telegram_control.LIMIT_CLOSE_TIMEOUT_S]
    assert "expired" in (await h.c.press(button(ask, "📖 By book"))).text


def test_the_timeouts_agree():
    from bulkdn import menu, telegram_control
    assert menu.BOOK_CLOSE_TIMEOUT_S == telegram_control.BOOK_CLOSE_TIMEOUT_S
    assert menu.LIMIT_CLOSE_TIMEOUT_S == telegram_control.LIMIT_CLOSE_TIMEOUT_S
    assert inspect.iscoroutinefunction(flatten_by_book)
