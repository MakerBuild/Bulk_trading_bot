"""Faults found by reading the trading core end to end, each reproduced here
against the real strategy, hedger, book and taker on a stand-in exchange."""

from __future__ import annotations

import asyncio
import time
import types

import pytest
import test_over_closed_exit as base
from bulk_api.common.enums import Side

import bulkdn.reconcile as rec
import bulkdn.strategy as strat
from bulkdn.config import LegConfig, TakerConfig
from bulkdn.feed import Quote
from bulkdn.liquidation import LiquidationGuard
from bulkdn.marketdata import MarketSpec
from bulkdn.pairing import Group
from bulkdn.positions import PositionBook
from bulkdn.sizing import plan_sizes
from bulkdn.state import Phase

BTC, MAKER, HEDGER, KEY = base.BTC, base.MAKER, base.HEDGER, base.KEY
STOCK = MarketSpec(symbol=BTC, tick_size=0.01, lot_size=0.01, min_notional=50.0)


class Feed:
    def __init__(self, price, depth=500.0):
        self.specs = {BTC: STOCK}
        self.depth = depth
        self.set(price)

    def set(self, price):
        self.price = price
        self.bids = [(price - 0.01, self.depth)]
        self.asks = [(price + 0.01, self.depth)]

    def quote(self, symbol):
        return Quote(symbol, self.bids[0][0], self.asks[0][0], self.price, age_s=0.0)

    def book_age_s(self, symbol):
        return 0.0

    def levels(self, symbol, bids, count):
        return (self.bids if bids else self.asks)[:count]

    def reference_price(self, symbol):
        return self.price


async def nothing(*args, **kwargs):
    return None


@pytest.fixture
def build(monkeypatch):
    def make(maker, hedger, price=100.0):
        s, ex, sessions, leg = base.build(monkeypatch, base.NARROW, maker=maker, hedger=hedger)
        feed = Feed(price)
        s.feed = s.chaser.feed = feed
        s.hedger.specs = feed.specs
        s.guard = LiquidationGuard(feed.specs, names={})
        for session in sessions.values():
            session.market = session.hedge_market  # what a dust sweep grows with
        s.chaser.own_orders = s.guard
        s.config.hold_minutes = types.SimpleNamespace(pick=lambda: 0.0005)
        s.chaser.settings = TakerConfig(slice_interval_s=0.0, poll_interval_s=0.01, fill_wait_s=0.2)
        s.notifier = types.SimpleNamespace(
            send_soon=lambda c: c.close() if hasattr(c, "close") else None,
            error=lambda *a, **k: None, halted=lambda reason: None,
        )

        async def read(*args, **kwargs):
            return set()

        monkeypatch.setattr(rec, "_read_what_can_be_read", read)
        monkeypatch.setattr(rec, "_read_until_closed", nothing)
        monkeypatch.setattr(rec, "FLATTEN_RETRY_PAUSE_S", 0.001)
        monkeypatch.setattr(strat, "SWEEP_PAUSE_S", 0.001)
        monkeypatch.setattr(strat, "LAST_PASS_PAUSE_S", 0.001)
        monkeypatch.setattr(s, "_cycle_report", nothing)
        return s, ex, sessions, leg, feed
    return make


def orders_of(ex, start=0):
    return ex.orders[start:]


# -- positions near the market's minimum -----------------------------------------------


def sized(size, margin, leverage=10.0):
    leg = LegConfig(symbol=BTC, size=size, leverage=leverage)
    return plan_sizes(
        legs=[leg], specs={BTC: STOCK}, prices={BTC: 100.0}, available_margin={"m": margin},
    ).legs[0].actual


def test_a_position_is_opened_with_room_to_close_it_again():
    assert sized(0.50, margin=1000.0) * 100.0 >= 60.0
    assert sized(0.90, margin=1000.0) == pytest.approx(0.90)
    # As written where the margin would not carry more.
    assert sized(0.50, margin=6.5) == pytest.approx(0.50)


async def test_a_size_the_price_has_left_under_the_minimum_is_still_traded(build):
    s, *_ = build(0.0, 0.0, price=90.0)
    assert s._closable(BTC, 0.52) * 90.0 >= 60.0
    assert s._closable(BTC, 2.0) == 2.0


async def test_a_remainder_under_the_minimum_is_closed_too(build):
    s, ex, _sessions, leg, feed = build(0.0, 0.0)
    leg.phase = Phase.IDLE
    task = asyncio.create_task(s._run_leg(KEY, 0.60, once=True))
    while leg.phase != Phase.HOLD:
        await asyncio.sleep(0.001)
    feed.set(75.0)  # $45: under the $50 minimum
    await asyncio.wait_for(task, 10)
    assert leg.phase == Phase.COMPLETE
    assert ex.held[MAKER] == pytest.approx(0.0) and ex.held[HEDGER] == pytest.approx(0.0)


async def test_something_left_on_the_other_side_does_not_jam_the_exit(build):
    s, ex, _sessions, leg, _feed = build(-0.52, 0.52)
    leg.phase = Phase.IDLE
    await asyncio.wait_for(s._run_leg(KEY, 0.6, once=True), 10)
    assert leg.phase == Phase.COMPLETE and len(ex.orders) < 12
    assert ex.held[MAKER] == pytest.approx(0.0) and ex.held[HEDGER] == pytest.approx(0.0)


def test_a_cap_the_price_took_under_the_minimum_does_not_stall(build):
    s, ex, _sessions, leg, _feed = build(0.0, 0.0)

    async def go():
        leg.phase = Phase.OPEN
        leg.target_size = 2.0
        leg.max_order_size = 0.49
        s.chaser.params[BTC] = types.SimpleNamespace(max_order_size=0.49)
        return await s.chaser.step(s._roles_for_key(KEY), leg)

    assert asyncio.run(go()).action == "placed"


async def test_a_slice_leaves_room_for_another_groups_unhedged_one(build):
    s, ex, _sessions, leg, _feed = build(0.0, 0.0)
    leg.phase = Phase.OPEN
    leg.target_size = 20.0
    s.chaser.params[BTC] = types.SimpleNamespace(max_order_size=20.0)
    s.chaser.max_net_exposure_usd = 500.0
    s.chaser.sessions["other"] = base.Session("other", ex, None)
    s.book.set_authoritative("other", BTC, 3.0)  # $300, the same way
    outcome = await s.chaser.step(s._roles_for_key(KEY), leg)
    assert outcome.action == "placed" and outcome.size * 100.0 <= 101.0


# -- an exit that did not close ----------------------------------------------------------


async def test_an_exit_whose_closing_failed_halts_instead_of_finishing(build):
    s, ex, sessions, leg, _feed = build(0.0, -2.0)
    leg.phase = Phase.EXIT

    async def step(roles, leg):
        leg.complete = True

    s.chaser = types.SimpleNamespace(
        step=step, cancel_leg=None, params={}, remaining_size=lambda *a: 0.0, interval_s=0.01,
    )
    sessions[HEDGER].close_error = TimeoutError("no answer")
    released = []
    s.pairing = types.SimpleNamespace(release=released.append)
    await asyncio.wait_for(s._run_group(1, s._groups[KEY], 2.0), 10)
    assert s._halt_reason and "could not be closed" in s._halt_reason
    assert not released and KEY in s._groups, "nothing would have watched it any more"
    assert s.state.legs[KEY].phase == Phase.EXIT, "a restart would not have found it"


@pytest.mark.parametrize("how", ["not closed", "no answer"])
async def test_a_remainder_grown_and_not_closed_is_not_let_go(build, how):
    s, ex, sessions, leg, _feed = build(0.0, -0.3)  # $30
    leg.phase = Phase.EXIT
    hedger = sessions[HEDGER]
    if how == "not closed":
        hedger.close_error = TimeoutError("no answer")
    else:
        async def market(symbol, is_buy, size, reduce_only=False):
            hedger._trade(is_buy, size, reduce_only)
            raise TimeoutError("no answer")

        hedger.market = market
    s.pairing = types.SimpleNamespace(release=lambda group_id: None)
    await asyncio.wait_for(s._run_group(1, s._groups[KEY], 2.0), 10)
    if how == "not closed":
        assert s._halt_reason and s.state.legs[KEY].phase == Phase.EXIT
    else:
        assert ex.held[HEDGER] == pytest.approx(0.0) and not s._halt_reason


async def test_an_open_cut_short_over_something_on_the_other_side_trades_no_more(build):
    s, _ex, _sessions, leg, _feed = build(-0.4, 0.4)
    leg.phase = Phase.OPEN
    leg.target_size = 2.0
    await s._cut_short(KEY, leg, "too long")
    assert leg.target_size == 0.0
    assert s.chaser.remaining_size(s._roles_for_key(KEY), leg) == 0.0
    leg.target_size = 2.0
    s.book.set_authoritative(MAKER, BTC, 0.7)
    await s._cut_short(KEY, leg, "too long")
    assert leg.target_size == pytest.approx(0.7)


async def test_a_resumed_run_that_finished_is_not_shown_as_holding(build):
    s, _ex, _sessions, leg, _feed = build(2.0, -2.0)
    leg.phase = Phase.HOLD
    s.state.phase = Phase.HOLD  # as recovery sets it
    s.pairing = types.SimpleNamespace(release=lambda group_id: None)
    await asyncio.wait_for(s._run_group(1, s._groups[KEY], 2.0), 10)
    assert not s.state.legs and s.state.summary_phase == Phase.IDLE


# -- stopping ----------------------------------------------------------------------------


async def test_a_stop_hedges_although_the_first_reads_fail(build, monkeypatch):
    s, ex, _sessions, leg, _feed = build(3.0, 0.0)
    leg.phase = Phase.OPEN
    calls = []

    async def sync(*args, **kwargs):
        calls.append(1)
        if len(calls) < 3:
            raise RuntimeError("HTTP 429")

    monkeypatch.setattr(s, "_sync_positions", sync)
    s._stop.set()
    await s._last_hedge_pass()
    assert ex.held[HEDGER] == pytest.approx(-3.0)


async def test_a_leg_still_waiting_for_its_read_is_waited_for(build, monkeypatch):
    s, ex, _sessions, leg, _feed = build(3.0, 0.0)
    leg.phase = Phase.OPEN
    calls = []

    async def sync(*args, sessions=None, **kwargs):
        calls.append(1)
        for session in sessions:
            s._read_at[session.pubkey] = time.monotonic()
        if len(calls) == 1:
            await asyncio.sleep(0.02)
            s._unread_since[MAKER] = time.monotonic()  # a late fill lands meanwhile

    monkeypatch.setattr(s, "_sync_positions", sync)
    s._stop.set()
    await s._last_hedge_pass()
    assert len(calls) >= 2 and ex.held[HEDGER] == pytest.approx(-3.0)


async def test_a_leg_that_stays_unhedged_is_named_in_the_alert(build, monkeypatch, caplog):
    s, _ex, _sessions, leg, _feed = build(3.0, 0.0)
    leg.phase = Phase.OPEN

    async def sync(*args, **kwargs):
        raise RuntimeError("HTTP 429")

    monkeypatch.setattr(s, "_sync_positions", sync)
    s._stop.set()
    await s._last_hedge_pass()
    alerts = [r.getMessage() for r in caplog.records if getattr(r, "alert", False)]
    assert any(KEY in line for line in alerts)


async def test_a_halt_does_not_wait_for_a_slow_read(build):
    s, *_ = build(1.0, -1.0)
    s._groups.clear()
    s._restored = []
    left = []

    async def slow():
        try:
            await asyncio.sleep(5.0)
        except asyncio.CancelledError:
            left.append("cancelled")
            raise

    s._target_reached = slow
    dispatcher = asyncio.create_task(s._dispatch_groups({}))
    await asyncio.sleep(0.05)
    s._trigger_halt("net exposure")
    await asyncio.wait_for(dispatcher, 0.5)
    await asyncio.sleep(0)
    assert left == ["cancelled"]


async def test_a_transfer_under_way_is_not_cut_off_by_a_stop(build):
    s, *_ = build(1.0, -1.0)
    done = []

    async def transfer():
        await asyncio.sleep(0.05)
        done.append(1)

    work = asyncio.create_task(s._unless_stopped(transfer(), finish=True))
    await asyncio.sleep(0.01)
    s._stop.set()
    assert await asyncio.wait_for(work, 0.03) is None and not done
    await asyncio.sleep(0.08)
    assert done


# -- the guard, the clock, and reads that overtake fills -----------------------------------


async def test_opening_over_opposite_dust_is_not_a_position_closed_from_outside(build, monkeypatch):
    s, ex, _sessions, leg, _feed = build(-0.4, 0.4)
    s._groups[KEY] = Group(BTC, maker=MAKER, takers=(HEDGER,), shares=(1.0,), maker_is_buy=True)
    leg.phase = Phase.OPEN
    leg.target_size = 0.2

    async def no(events):
        return False

    monkeypatch.setattr(s, "_liquidation_confirmed", no)
    monkeypatch.setattr(s, "_cancel_resting", nothing)
    monkeypatch.setattr(strat, "SHRINK_RECHECK_DELAYS_S", (0.001, 0.002))
    assert not await s._guard_liquidation(s._phases_by_account())
    outcome = await s.chaser.step(s._roles_for_key(KEY), leg)
    assert outcome.action == "placed" and s.book.effective(MAKER, BTC) == pytest.approx(0.2)
    assert not await s._guard_liquidation(s._phases_by_account())
    assert s._halt_reason is None


def fill(size, late_s, trade_id):
    return types.SimpleNamespace(
        symbol=BTC, side=Side.BUY, size=size, price=100.0, trade_id=trade_id,
        timestamp=int((time.time() - late_s) * 1000),
    )


async def test_setting_the_computers_clock_does_not_make_every_fill_late(build, monkeypatch):
    s, _ex, sessions, *_ = build(0.0, 0.0)
    real = time.time
    s._note_fill_delay(sessions[MAKER], fill(1.0, 0.0, "a"))
    stamped = fill(1.0, 0.0, "b")
    monkeypatch.setattr(strat.time, "time", lambda: real() + 3.0)
    s._note_fill_delay(sessions[MAKER], stamped)
    assert not s._stream_lagging(sessions[MAKER])


@pytest.fixture
def lateness(build, monkeypatch):
    """How late a fill is judged, `wait` seconds after the one before."""
    s, _ex, sessions, *_ = build(0.0, 0.0)
    now = [time.monotonic()]
    monkeypatch.setattr(strat.time, "monotonic", lambda: now[0])

    def judge(delay, wait=0.0):
        now[0] += wait
        stamp = (now[0] + strat._WALL_OFFSET_S - delay) * 1000
        return s._note_fill_delay(sessions[MAKER], types.SimpleNamespace(timestamp=stamp))
    return judge


async def test_a_drifted_clock_is_got_used_to(lateness):
    lateness(0.0)
    late = [lateness(2.0, wait=30.0) for _ in range(140)]
    assert late[0] == pytest.approx(2.0, abs=0.01) and late[-1] == pytest.approx(0.0, abs=0.01)


async def test_a_socket_behind_for_half_an_hour_is_still_behind(lateness):
    lateness(0.05)
    assert all(lateness(12.0, wait=30.0) > 9.0 for _ in range(60))


async def test_the_first_fill_after_a_long_hold_is_not_its_own_measure(lateness):
    lateness(0.05)
    assert lateness(20.0, wait=3_600.0) > 19.0
    assert lateness(20.0) > 19.0


async def test_a_fill_a_read_has_already_counted_is_not_hedged_twice(build, monkeypatch):
    s, ex, sessions, leg, _feed = build(5.0, -5.0)
    leg.phase = Phase.OPEN
    for session in sessions.values():
        session.owns_this_update = lambda: True
    monkeypatch.setattr(s, "_settle_doubt_soon", lambda key: None)
    handler = s._make_fill_handler(sessions[MAKER])
    s._note_fill_delay(sessions[MAKER], fill(1e-9, 0.0, "floor"))
    # A read begun after the fill counts it, and it is hedged from that.
    ex.held[MAKER] = 6.0
    s.book.apply_read(
        MAKER, [types.SimpleNamespace(symbol=BTC, size=6.0)], time.monotonic(), force=True)
    s._read_at[MAKER] = time.monotonic()
    await s._hedge_leg(s._roles_for_key(KEY))
    assert ex.held[HEDGER] == pytest.approx(-6.0)
    # Its event arrives over half a second later.
    handler(fill(1.0, 0.6, "t1"))
    assert s.book.effective(MAKER, BTC) == pytest.approx(6.0)
    assert s._waiting_for(MAKER), "nothing says for certain that the read had it"


async def test_a_fill_a_skipped_read_did_not_count_is_counted(build, monkeypatch):
    """The read went out after the fill, but the stream had just spoken, so its
    answer was not used. Taken for one that had the fill, it lost it."""
    s, ex, sessions, leg, _feed = build(3.0, -1.0)
    leg.phase = Phase.OPEN
    for session in sessions.values():
        session.owns_this_update = lambda: True
    monkeypatch.setattr(s, "_settle_doubt_soon", lambda key: None)
    handler = s._make_fill_handler(sessions[MAKER])
    s._note_fill_delay(sessions[MAKER], fill(1e-9, 0.0, "floor"))
    handler(fill(1.0, 0.0, "t1"))
    assert s.book.apply_read(
        MAKER, [types.SimpleNamespace(symbol=BTC, size=5.0)], time.monotonic()) == [BTC]
    s._read_at[MAKER] = time.monotonic()
    handler(fill(1.0, 0.4, "t2"))
    assert s.book.effective(MAKER, BTC) == pytest.approx(5.0)


# -- close by book ----------------------------------------------------------------------


async def test_close_by_book_sends_nothing_more_until_it_has_read(monkeypatch):
    ex = base.Exchange(a=4.0, b=-4.0)
    feed = Feed(100.0, depth=2.0)
    down = [False]

    class Account(base.Session):
        def full_account(self):
            if down[0]:
                raise RuntimeError("HTTP 429")
            return {"positions": [{"symbol": BTC, "size": ex.held[self.pubkey]}]}

    accounts = {p: Account(p, ex, lambda *a: None) for p in "ab"}
    take = accounts["a"].take

    async def first_slice_then_dark(*args, **kwargs):
        answer = await take(*args, **kwargs)
        down[0] = True
        return answer

    accounts["a"].take = first_slice_then_dark
    monkeypatch.setattr(rec, "FLATTEN_READ_INTERVAL_S", 0.001)
    monkeypatch.setattr(rec, "FLATTEN_RETRY_PAUSE_S", 0.001)
    monkeypatch.setattr(rec, "READ_GRACE_S", 0.1)
    closed = await rec.flatten_by_book(
        accounts, PositionBook(), feed, [BTC],
        settings=TakerConfig(fill_wait_s=0.02, slice_interval_s=0.0), timeout_s=0.2,
    )
    assert not closed
    sold = 4.0 - ex.held["a"]
    assert 0.0 < sold <= 1.01, "it went on closing one side blind"
