"""📅 The weekly report tells a bet on the price from the cost of trading.

A position no other account hedged makes or loses whatever the price does.
Counted as spread, a good week traded by hand read as a negative cost and a bad
one as a huge one. It has a line of its own, outside Spent.
"""

import datetime as dt
import json
import time

import pytest

from bulkdn import weekly

START, END = weekly.week_window(9)
HOUR, DAY = dt.timedelta(hours=1), dt.timedelta(days=1)
NOW = END + 5 * DAY
MASTER, SUB, OTHER = "Mmmm1111", "Ssss1111", "Mmmm2222"
PRICE = 200.0  # of everything, now
FEE = 0.001


def ns(moment):
    return int(moment.timestamp() * 1e9)


class Exchange:
    """What the public endpoints answer about accounts that held `held`:
    account -> (opened, closed or None, signed size, price in, price out)."""

    def __init__(self, held, *, kept_fills=None, kept_closed=None, broken=()):
        self.held, self.broken = held, broken
        self.kept_fills, self.kept_closed = kept_fills or {}, kept_closed or {}

    def fills(self, user):
        rows = []
        for opened, closed, size, price_in, price_out in self.held[user]:
            for when, amount, price in ((opened, size, price_in), (closed, -size, price_out)):
                if when is not None:
                    rows.append({"symbol": "MU-USD", "amount": abs(amount), "price": price, "isBuy": amount > 0,
                                 "fee": -FEE * abs(amount) * price, "maker": user, "taker": "Xxxx9999",
                                 "slot": 1, "sequence": f"{user}{len(rows)}", "timestamp": ns(when)})
        return sorted(rows, key=lambda row: -row["timestamp"])

    def closed(self, user):
        return [{"symbol": "MU-USD", "maxQuantity": size, "totalVolume": 2 * abs(size), "avgOpenPrice": price_in,
                 "avgClosePrice": price_out, "realizedPnl": size * (price_out - price_in),
                 "fees": -FEE * abs(size) * (price_in + price_out), "openTime": ns(opened), "closeTime": ns(closed)}
                for opened, closed, size, price_in, price_out in reversed(self.held[user]) if closed is not None]

    def account(self, user):
        still = [(size, price) for _o, closed, size, price, _ in self.held[user] if closed is None]
        realized = sum(row["realizedPnl"] for row in self.closed(user))
        unrealized = sum(size * (PRICE - price) for size, price in still)
        fees = sum(row["fee"] for row in self.fills(user))
        return {"margin": {"totalMargin": 1000.0 + realized + fees, "unrealizedPnl": unrealized,
                           "realizedPnl": realized, "fees": fees, "funding": 0.0},
                "positions": [{"symbol": "MU-USD", "size": size, "notional": size * PRICE, "realizedPnl": 0.0,
                               "unrealizedPnl": size * (PRICE - price)} for size, price in still]}

    def post(self, body):
        user, kind = body["user"], body["type"]
        if kind in self.broken:
            raise ValueError("no such history")
        if kind == "fullAccount":
            return {"fullAccount": self.account(user)}
        rows = {"fills": lambda: self.fills(user)[:self.kept_fills.get(user)],
                "positions": lambda: self.closed(user)[:self.kept_closed.get(user)],
                "fundingHistory": list,
                "activityHistory": lambda: [{"from": "Xxxx9999", "to": user, "amount": 1000.0,
                                             "status": "completed", "timestamp": ns(START - 30 * DAY)}]}[kind]()
        return {"data": rows, "page": {"nextCursor": None}}

    def week(self, number=9, trees=None, saved_in=None):
        return weekly.build_report("https://api", trees or [list(self.held)], number, post=self.post,
                                   get_json=get_json, saved_in=saved_in)


def get_json(url):
    return {"markPrice": PRICE} if "/ticker/" in url else {"categories": {}}


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    monkeypatch.setattr(time, "time", NOW.timestamp)


def adds_up(report):
    """The balances and the costs agree on what was spent."""
    assert report.spent == pytest.approx(report.fees + report.price + report.funding)
    return report


BET = (START + DAY, START + DAY + 2 * HOUR, 10.0, 100.0, 140.0)  # +$400


def test_a_position_with_no_hedge_is_not_a_cost():
    r = adds_up(Exchange({MASTER: [BET]}).week())
    assert r.unhedged == pytest.approx(400.0)
    assert r.price == pytest.approx(0.0, abs=1e-6) and r.spent == pytest.approx(2.4)
    lines = weekly.render(r)
    assert "Spent     $2.40" in lines
    assert "  fees $2.40 + spread/slippage $0.00 + funding $0.00" in lines
    assert any(line.startswith("Trading PnL  +$400.00  (") for line in lines)
    assert "Volume    $2,400  (10.00 bps, 0.1000%)" in lines


def test_a_loss_on_one_is_not_a_cost_either():
    r = adds_up(Exchange({MASTER: [(*BET[:2], -10.0, 100.0, 140.0)]}).week())
    assert r.unhedged == pytest.approx(-400.0) and r.spent == pytest.approx(2.4)
    assert any(line.startswith("Trading PnL  -$400.00  (") for line in weekly.render(r))


@pytest.mark.parametrize("tree", [[[MASTER, SUB]], [[MASTER], [SUB]]])
def test_a_hedged_pair_costs_its_spread(tree):
    late = dt.timedelta(seconds=20)
    r = adds_up(Exchange({
        MASTER: [BET], SUB: [(BET[0] + late, BET[1] + late, -10.0, 99.9, 140.2)],
    }).week(trees=tree))
    assert r.unhedged == 0.0 and r.price == pytest.approx(3.0)
    assert not any("Trading PnL" in line for line in weekly.render(r))


def test_a_leg_closed_before_its_hedge_came_is_slippage():
    r = adds_up(Exchange({MASTER: [(BET[0], BET[0] + dt.timedelta(seconds=40), 10.0, 100.0, 99.0)]}).week())
    assert r.unhedged == 0.0 and r.price == pytest.approx(10.0)


def test_a_bet_beside_a_hedged_pair_is_told_apart():
    pair = (START + 3 * DAY, START + 3 * DAY + HOUR)
    r = adds_up(Exchange({
        MASTER: [BET, (*pair, 5.0, 100.0, 90.0)], SUB: [(*pair, -5.0, 99.9, 90.1)],
    }).week())
    assert r.unhedged == pytest.approx(400.0) and r.price == pytest.approx(1.0)


def test_a_small_position_the_other_way_is_no_hedge():
    r = adds_up(Exchange({MASTER: [BET], SUB: [(*BET[:2], -1.0, 100.0, 140.0)]}).week())
    assert r.unhedged == pytest.approx(400.0), "the small one is hedged, the large one is not"


# One held across the week's end, closed at 150 two days into the next, after
# one that was opened and closed inside the week.
ACROSS = (END - DAY, END + 2 * DAY, 10.0, 100.0, 150.0)


def test_a_bet_held_over_the_weeks_end_is_split_like_the_balance():
    exchange = Exchange({MASTER: [BET, ACROSS]})
    this, following = adds_up(exchange.week(9)), adds_up(exchange.week(10))
    # Valued at today's price at the boundary, as the balance is.
    assert this.unhedged == pytest.approx(400.0 + 10 * (PRICE - 100.0))
    assert following.unhedged == pytest.approx(10 * (150.0 - PRICE))
    assert this.price == pytest.approx(0.0, abs=1e-6) and following.price == pytest.approx(0.0, abs=1e-6)


@pytest.mark.parametrize("open_is_hedged", [False, True])
def test_a_bet_and_a_pair_across_the_same_boundary(open_is_hedged):
    held = (ACROSS[1] + HOUR, None, 10.0, 160.0, None)
    hedge = [(held[0], None, -10.0, 159.9, None)]
    exchange = Exchange({MASTER: [ACROSS, held], SUB: hedge if open_is_hedged else []})
    this, following = adds_up(exchange.week(9)), adds_up(exchange.week(10))
    assert this.unhedged == pytest.approx(10 * (PRICE - 100.0))
    still = 0.0 if open_is_hedged else 10 * (PRICE - 160.0)
    assert following.unhedged == pytest.approx(10 * (150.0 - PRICE) + still)
    assert following.price == pytest.approx(1.0 if open_is_hedged else 0.0, abs=1e-6)


def test_a_hedged_position_across_the_boundary_and_a_bet_open_now():
    exchange = Exchange({
        MASTER: [ACROSS, (ACROSS[1] + HOUR, None, 10.0, 160.0, None)],
        SUB: [(*ACROSS[:2], -10.0, 99.9, 150.1)],
    })
    this, following = adds_up(exchange.week(9)), adds_up(exchange.week(10))
    assert this.unhedged == pytest.approx(0.0, abs=1e-6)
    assert following.unhedged == pytest.approx(10 * (PRICE - 160.0))


def test_the_total_across_the_weeks_is_the_sum_of_them():
    exchange = Exchange({MASTER: [BET, ACROSS]})
    summary = weekly.build_summary("https://api", [[MASTER]], [9, 10], post=exchange.post, get_json=get_json)
    whole = adds_up(summary.whole)
    assert whole.unhedged == pytest.approx(900.0) == pytest.approx(sum(r.unhedged for r in summary.reports))
    lines = weekly.render_summary(summary)
    assert any(line.startswith("Trading PnL  +$900.00  (") for line in lines)


# -- accounts whose trades are partly gone ---------------------------------------


def test_from_closed_positions_alone():
    exchange = Exchange({MASTER: [BET, ACROSS]}, kept_fills={MASTER: 1})
    this, following = adds_up(exchange.week(9)), adds_up(exchange.week(10))
    assert not this.missing
    # Without the trades one counts where it was closed, here as in the costs.
    assert (this.unhedged, following.unhedged) == pytest.approx((400.0, 500.0))
    assert this.price == pytest.approx(0.0, abs=1e-6) == pytest.approx(following.price, abs=1e-6)


def test_with_one_accounts_positions_gone_nothing_is_called_a_bet():
    # The sub's side of the pair is no longer among its closed positions: the
    # master's would look like a bet.
    exchange = Exchange({MASTER: [BET], SUB: [(*BET[:2], -10.0, 99.9, 140.2),
                                              (END + DAY, END + DAY + HOUR, -1.0, 100.0, 100.0)]},
                        kept_closed={SUB: 1})
    r = adds_up(exchange.week())
    assert r.unhedged == 0.0 and r.price == pytest.approx(3.0)


def test_closed_positions_that_cannot_be_read_do_not_stop_the_report():
    r = adds_up(Exchange({MASTER: [BET]}, broken=("positions",)).week())
    assert r.unhedged == 0.0 and r.spent == pytest.approx(2.4 - 400.0)


def test_the_result_is_saved_with_the_weeks_totals(tmp_path):
    path = str(tmp_path / "week_totals.json")
    exchange = Exchange({MASTER: [BET, ACROSS]})
    for week in (8, 9):
        weekly.keep_totals("https://api", [[MASTER]], week, path, post=exchange.post, get_json=get_json)
    saved = json.loads((tmp_path / "week_totals.json").read_text())["9"][MASTER]
    assert saved["unhedged"] == pytest.approx(1400.0)
    # Later neither its trades nor its closed positions go back that far.
    exchange.kept_fills, exchange.kept_closed = {MASTER: 1}, {MASTER: 1}
    r = adds_up(exchange.week(9, saved_in=path))
    assert not r.missing and r.unhedged == pytest.approx(1400.0)
    assert r.price == pytest.approx(0.0, abs=1e-6)


def test_accounts_read_one_after_another_still_hedge_each_other(monkeypatch):
    # The pair was closed after the master was read and before the sub was: the
    # master's side still looks open, and minutes pass until the last account.
    began = NOW - dt.timedelta(seconds=30)
    exchange = Exchange({MASTER: [(began, None, 10.0, 100.0, None)],
                         SUB: [(began, NOW + dt.timedelta(seconds=5), -10.0, 100.0, 101.0)]})
    ticks = iter(range(10**6))
    monkeypatch.setattr(time, "time", lambda: NOW.timestamp() + 60.0 * next(ticks))
    assert exchange.week(10).unhedged == 0.0
