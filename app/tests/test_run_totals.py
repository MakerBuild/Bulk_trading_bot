"""What a run has cost is added up as it goes, not read again from its start.

The exchange keeps only each account's latest few thousand fills. A run past
that saw its volume and fees stop growing, and never reached its target.
"""

from __future__ import annotations

import pytest

from bulkdn import fees
from bulkdn.fees import RunTotals
from bulkdn.state import StateStore, StrategyState

T0 = 1_790_000_000_000.0  # ms
KEPT = 50


class Exchange:
    """Each account's fills, newest first, the latest KEPT of them only."""

    def __init__(self):
        self.rows: dict[str, list[dict]] = {}
        self.sequence = 0
        self.fail_at: int | None = None
        self.pages = 0

    def trade(self, maker, taker, at_s, usd=100.0, buy_taker=True):
        self.sequence += 1
        for user in {maker, taker}:
            mine = user == taker
            self.rows.setdefault(user, []).insert(0, {
                "maker": maker, "taker": taker, "symbol": "NVDA-USD", "amount": usd / 100, "price": 100.0,
                "isBuy": buy_taker if mine else not buy_taker, "fee": -0.01 * usd / 100 if mine else 0.0,
                "slot": 7, "sequence": self.sequence, "timestamp": int((T0 + at_s * 1000) * 1e6),
            })

    def page(self, http, user, limit, cursor):
        self.pages += 1
        if self.fail_at is not None and self.pages >= self.fail_at:
            raise ConnectionError("429")
        start = int(cursor or 0)
        kept = self.rows.get(user, [])[:KEPT]
        end = start + 20
        return kept[start:end], str(end) if end < len(kept) else None


@pytest.fixture
def exchange(monkeypatch):
    ex = Exchange()
    monkeypatch.setattr(fees, "fills_page", ex.page)
    return ex


TREES = [["M", "S"]]


def test_a_run_longer_than_the_exchange_remembers_keeps_growing(exchange):
    run = RunTotals(T0)
    for i in range(300):
        exchange.trade("x", "M", i * 60, buy_taker=True)
        exchange.trade("x", "S", i * 60 + 1, buy_taker=False)
        if i % 20 == 0:
            run.update(None, TREES)
    total = run.update(None, TREES)
    assert total.fills == 600 and total.volume_usd == pytest.approx(60_000.0)
    assert total.fees_usd == pytest.approx(-6.0)
    assert total.price_result_usd({"NVDA-USD": 100.0}) == pytest.approx(0.0)
    # Read the old way, only what is kept is seen.
    assert fees.realised_for_trees(None, TREES, since_ms=T0).fills == 2 * KEPT


def test_nothing_is_added_twice_and_nothing_from_before_the_run(exchange):
    exchange.trade("x", "M", -5)
    exchange.trade("x", "M", 5)
    run = RunTotals(T0)
    for _ in range(3):
        assert run.update(None, TREES).volume_usd == pytest.approx(100.0)


def test_a_fill_that_reaches_the_history_late_is_counted(exchange):
    exchange.trade("x", "M", 100)
    run = RunTotals(T0)
    run.update(None, TREES)
    exchange.trade("x", "M", 95)
    assert run.update(None, TREES).fills == 2


def test_a_trade_between_our_own_accounts_is_one_trade_and_both_fees(exchange):
    exchange.trade("M", "S", 5)
    total = RunTotals(T0).update(None, TREES)
    assert total.volume_usd == pytest.approx(100.0)
    assert total.self_trade_volume_usd == pytest.approx(100.0)
    # Under two keys the exchange cannot tell they are ours: not a self-trade.
    apart = RunTotals(T0).update(None, [["M"], ["S"]])
    assert apart.volume_usd == pytest.approx(100.0) and apart.self_trade_volume_usd == 0.0


def test_a_read_that_fails_half_way_counts_nothing_twice(exchange):
    for i in range(45):
        exchange.trade("x", "M", i)
        exchange.trade("x", "S", i)
    run = RunTotals(T0)
    exchange.fail_at = 5  # on S's second page
    with pytest.raises(ConnectionError):
        run.update(None, TREES)
    exchange.fail_at = None
    assert run.update(None, TREES).fills == 90


def test_a_restarted_run_carries_on(exchange, tmp_path):
    for i in range(80):
        exchange.trade("x", "M", i)
        if i == 40:
            run = RunTotals(T0)
            run.update(None, TREES)
    state = StrategyState(baseline_at=T0 / 1000)
    state.run_totals = run.to_dict()
    store = StateStore(str(tmp_path / "s.json"))
    store.save(state)
    again = store.load()
    assert RunTotals(T0, again.run_totals).update(None, TREES).fills == 80
    # Another run's figures are not this one's.
    assert RunTotals(T0 + 1, again.run_totals).total.fills == 0
    # Kept for the Progress screen once the run is over, up to its end.
    again.remember_run(T0 / 1000 + 60)
    again.clear_baseline()
    assert again.run_totals == {}
    ended = RunTotals(T0, again.last_run_totals).update(None, TREES, until_ms=T0 + 60_000)
    assert ended.fills == 61


def test_asking_for_what_to_save_does_not_wait_for_a_read(exchange, monkeypatch):
    """It is asked for on the event loop, and a read takes seconds."""
    exchange.trade("M", "S", 1)
    run = RunTotals(T0)
    run.update(None, TREES)
    before = run.to_dict()
    asked = []
    monkeypatch.setattr(fees, "fills_page", lambda *a: asked.append(run.to_dict()) or ([], None))
    run.update(None, TREES)  # deadlocks if `to_dict` wants the lock this holds
    assert asked[0] == before and before["fills"] == 2
