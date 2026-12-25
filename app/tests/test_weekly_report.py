"""📅 The weekly report: an AURA week's spend, from balances worked back from today.

The exchange keeps no balance history, so the balance at each end of the week
is today's minus everything that moved it since. These tests build a small
history by hand and check that the arithmetic closes: what the balances say
was spent is what the fees, the trades and the funding cost.
"""

import asyncio
import datetime as dt
import json
import types

import pytest
import requests

from bulkdn import telegram_control as tc
from bulkdn import weekly

from test_telegram_control import Harness, button
from test_telegram_settings import all_labels

UTC = dt.timezone.utc
START, END = weekly.week_window(9)

# Made-up pubkeys. One master with one sub, and a second master alone.
M1, S1, M2 = "Mmmm1111", "Ssss1111", "Mmmm2222"
OUTSIDE = "Xxxx9999"


def ns(moment: dt.datetime) -> int:
    return int(moment.timestamp() * 1e9)


def fill(user, buy, amount, price, fee, when, seq):
    return {"symbol": "NVDA-USD", "amount": amount, "price": price, "isBuy": buy, "fee": fee,
            "maker": user, "taker": OUTSIDE, "slot": 1, "sequence": seq, "timestamp": ns(when)}


DAY = dt.timedelta(days=1)
FILLS = {
    # Inside the week: a hedged pair, opened and closed, each leg $1000.
    M1: [
        fill(M1, False, 5.0, 200.0, -0.15, START + 2 * DAY, 4),   # close: sell
        fill(M1, True, 5.0, 200.1, -0.15, START + DAY, 2),        # open: buy
    ],
    S1: [
        fill(S1, True, 5.0, 200.05, -0.15, START + 2 * DAY, 3),   # close: buy back
        fill(S1, False, 5.0, 199.95, -0.15, START + DAY, 1),      # open: sell
    ],
    # After the week ended: must move the end balance, not the week's figures.
    M2: [fill(M2, True, 1.0, 100.0, -0.02, END + DAY, 9), fill(M2, False, 1.0, 100.0, -0.02, END + DAY, 10)],
}
FUNDING = {M1: [{"payment": -0.05, "timestamp": ns(START + DAY)}], S1: [], M2: []}
ACTIVITY = {
    M1: [
        # Own money moving between own accounts: cancels out.
        {"from": M1, "to": S1, "amount": 50.0, "status": "completed", "timestamp": ns(START + 3 * DAY)},
        # From outside: money in, not earnings.
        {"from": OUTSIDE, "to": M1, "amount": 7.25, "status": "completed", "timestamp": ns(START + 4 * DAY)},
    ],
    S1: [{"from": M1, "to": S1, "amount": 50.0, "status": "completed", "timestamp": ns(START + 3 * DAY)}],
    M2: [],
}
EQUITY = {M1: 300.0, S1: 350.0, M2: 99.96}


def post(body):
    user, kind = body["user"], body["type"]
    if kind == "fullAccount":
        return {"fullAccount": {"margin": {"totalMargin": EQUITY[user], "unrealizedPnl": 0.0},
                                "positions": []}}
    rows = {"fills": FILLS, "fundingHistory": FUNDING, "activityHistory": ACTIVITY}[kind][user]
    return {"data": rows, "page": {"nextCursor": None}}


def get_json(url):
    if "/ticker/" in url:
        return {"markPrice": 200.0}
    wallet = url.rsplit("/", 1)[-1]
    return {"categories": {
        "mainnet_week9_trading": 1500 if wallet == M1 else 0,
        "mainnet_week9_maker": 20 if wallet == M1 else 0,
        "mainnet_week8_trading": 999,
        # The Gauntlet's own week numbering: its week 3 is mainnet week 9.
        "challenger_week_3_gauntlet": 400 if wallet == M1 else 0,
        "challenger_week_2_gauntlet": 777,
    }}


def report():
    return weekly.build_report("https://api", [[M1, S1], [M2]], 9, post=post, get_json=get_json)


# -- the week ------------------------------------------------------------------


def test_week_nine_is_the_week_paid_on_november_7():
    assert weekly.week_window(9) == (
        dt.datetime(2026, 10, 31, 13, 0, tzinfo=UTC), dt.datetime(2026, 11, 7, 13, 0, tzinfo=UTC),
    )


@pytest.mark.parametrize("now, week", [
    (dt.datetime(2026, 11, 7, 12, 59, tzinfo=UTC), 8),
    (dt.datetime(2026, 11, 7, 13, 0, tzinfo=UTC), 9),
    (dt.datetime(2026, 11, 13, 9, 0, tzinfo=UTC), 9),
])
def test_the_last_finished_week_turns_over_at_saturday_13_utc(now, week):
    assert weekly.last_finished_week(now) == week


# -- the money -------------------------------------------------------------------


def test_the_balances_and_the_trades_agree_on_what_was_spent():
    r = report()
    fees = 0.6
    price = (200.1 - 200.0) * 5 + (200.05 - 199.95) * 5   # 1.0
    funding = 0.05
    assert r.fees == pytest.approx(fees)
    assert r.price == pytest.approx(price)
    assert r.funding == pytest.approx(funding)
    assert r.spent == pytest.approx(fees + price + funding)


def test_money_from_outside_is_not_counted_as_earned():
    r = report()
    assert r.external_net == pytest.approx(7.25)
    # The end balance includes it; the spend does not.
    assert r.balance_end - r.balance_start == pytest.approx(7.25 - r.spent)


def test_trading_after_the_week_moves_only_the_end_balance():
    r = report()
    # M2 traded after the week: 0.04 of fees between the week's end and now.
    assert r.balance_end == pytest.approx(sum(EQUITY.values()) + 0.04)
    assert r.volume == pytest.approx(4 * 1000.0, rel=1e-3)


def test_this_weeks_aura_only():
    r = report()
    assert r.points == {
        M1: {"trading": 1500.0, "maker": 20.0, "gauntlet": 400.0},
        M2: {"trading": 0.0, "maker": 0.0, "gauntlet": 0.0},
    }
    assert r.total_points == 1920


def test_the_rendered_report():
    lines = "\n".join(weekly.render(report(), {M1: "M1", M2: "M2"}))
    assert "Week 9: Oct 31 13:00 -> Nov 07 13:00 UTC" in lines
    assert "Spent     $1.65" in lines
    assert "AURA      1,920  (M1 1,920, M2 0)" in lines
    assert "gauntlet 400" in lines
    assert "per AURA" in lines and "-0.00" not in lines


@pytest.mark.parametrize("week, expected", [
    (9, {"trading": 10.0, "gauntlet": 3.0}),
    (7, {"trading": 7.0, "gauntlet": 1.0}),
    (6, {"trading": 6.0}),
])
def test_the_gauntlet_counts_in_the_mainnet_week_it_was_paid_with(week, expected):
    categories = {
        "mainnet_week9_trading": 10, "challenger_week_3_gauntlet": 3,
        "mainnet_week7_trading": 7, "challenger_week_1_gauntlet": 1,
        "mainnet_week6_trading": 6, "predeposit_week9": 99,
    }
    assert weekly.week_points(categories, week) == expected


def test_history_reading_stops_at_the_week_start():
    calls = []
    old = {"timestamp": ns(START - DAY), "amount": 1}
    new = {"timestamp": ns(START + DAY), "amount": 1}

    def paged(body):
        calls.append(body.get("cursor"))
        if body.get("cursor") is None:
            return {"data": [new], "page": {"nextCursor": "c2"}}
        if body["cursor"] == "c2":
            return {"data": [new, old], "page": {"nextCursor": "c3"}}
        raise AssertionError("read past the week start")

    rows, complete = weekly.rows_since(paged, "fills", M1, START.timestamp())
    assert complete and len(rows) == 2 and calls == [None, "c2"]


# -- the Telegram button ------------------------------------------------------------


class Weekly(Harness):
    def __init__(self, tmp_path, now=dt.datetime(2026, 11, 7, 13, 40, tzinfo=UTC), points=1500):
        super().__init__()
        self.now_utc = now
        self.built = []

        def build(config, trees, week):
            self.built.append((trees, week))
            r = report()
            r.points = {M1: {"trading": float(points)}}
            return r

        self.c.trees_fn = lambda config: [
            types.SimpleNamespace(index=1, accounts=(M1, S1)),
            types.SimpleNamespace(index=2, accounts=(M2,)),
        ]
        self.c.report_fn = build
        self.c.weekly_path = str(tmp_path / "weekly_report.json")
        self.c.weekly = self.c._load_weekly()
        self.c.utcnow = lambda: self.now_utc

    async def finished(self):
        while any(not task.done() for task in self.c._reports.values()):
            await asyncio.sleep(0)


def test_the_keyboard_has_the_weekly_report():
    assert tc.KEYBOARD["📅 Weekly report"] == "/week"
    assert ["📅 Weekly report"] in tc._KEYBOARD_ROWS


async def test_the_button_sends_last_weeks_report(tmp_path):
    h = Weekly(tmp_path)
    reply = await h.say("📅 Weekly report")
    assert "Week 9" in reply.text
    await h.finished()
    assert h.built[0] == ([[M1, S1], [M2]], 9)
    sent = h.sent[-1]
    assert sent.startswith("📅 <b>Week 9</b>") and "Spent" in sent and "M1 1,500" in sent


async def test_an_earlier_week_and_one_not_over_yet(tmp_path):
    h = Weekly(tmp_path)
    reply = await h.say("📅 Weekly report")
    await h.finished()
    await h.c.press(button(reply, "Week 8 · 24.10–31.10"))
    await h.finished()
    assert h.built[-1][1] == 8
    assert "not ended yet" in (await h.say("/week 10")).text


async def test_the_recent_weeks_are_offered_by_their_dates(tmp_path):
    h = Weekly(tmp_path, now=dt.datetime(2026, 12, 6, 9, 0, tzinfo=UTC))
    reply = await h.say("📅 Weekly report")
    labels = all_labels(reply)
    assert "✅ Week 13 · 28.11–05.12" in labels, "the newest finished week, marked"
    assert "Week 6 · 10.10–17.10" in labels, "eight weeks back"
    assert "◀️ Earlier: week 5" in labels
    await h.finished()


async def test_another_week_can_be_asked_for_while_one_is_built(tmp_path):
    h = Weekly(tmp_path, now=dt.datetime(2026, 12, 6, 9, 0, tzinfo=UTC))
    await h.say("📅 Weekly report")
    second = await h.c.press("wk:11")
    assert "⏳ Week 11" in second.text, "refused while week 13 was still on its way"
    again = await h.c.press("wk:11")
    assert "already being put together" in again.text
    await h.finished()
    assert sorted(week for _trees, week in h.built) == [11, 13]
    # The stand-in report always says week 9; what counts is that both arrived.
    assert sum(sent.startswith("📅 <b>Week") for sent in h.sent) == 2


async def test_a_week_far_back_shows_the_weeks_around_it(tmp_path):
    h = Weekly(tmp_path, now=dt.datetime(2026, 12, 6, 9, 0, tzinfo=UTC))
    reply = await h.say("/week 2")
    labels = all_labels(reply)
    assert "✅ Week 2 · 12.09–19.09" in labels
    assert "Newest: week 13 ▶️" in labels
    assert all(len(data.encode()) <= 64 for row in reply.buttons for _label, data in row)
    await h.finished()


async def test_saturday_reports_are_sent_once_each(tmp_path):
    h = Weekly(tmp_path)
    reply = await h.c.press("wkauto:on")
    assert "every Saturday" in reply.text
    assert json.loads((tmp_path / "weekly_report.json").read_text())["enabled"] is True

    await h.c._weekly_tick()
    assert len(h.built) == 1 and "Week 9" in h.sent[-1]
    await h.c._weekly_tick()
    assert len(h.built) == 1, "the same week was sent twice"

    # A restart keeps the switch and what was sent.
    again = Weekly(tmp_path)
    assert again.c.weekly == {"enabled": True, "last_sent": 9}


async def test_it_waits_half_an_hour_after_the_payout(tmp_path):
    h = Weekly(tmp_path, now=dt.datetime(2026, 11, 7, 13, 10, tzinfo=UTC))
    await h.c.press("wkauto:on")
    await h.c._weekly_tick()
    assert h.built == []


async def test_it_waits_for_the_indexer_then_sends_without_it(tmp_path):
    h = Weekly(tmp_path, points=0)
    await h.c.press("wkauto:on")
    await h.c._weekly_tick()
    assert h.built and len(h.sent) == 0, "sent before the week's AURA was filed"
    h.now_utc = dt.datetime(2026, 11, 7, 19, 30, tzinfo=UTC)
    await h.c._weekly_tick()
    assert "Week 9" in h.sent[-1]


async def test_switched_off_nothing_is_sent(tmp_path):
    h = Weekly(tmp_path)
    await h.c.press("wkauto:on")
    assert "No more" in (await h.c.press("wkauto:off")).text
    await h.c._weekly_tick()
    assert h.built == []


# -- the average cost across every week -------------------------------------------


def all_weeks(weeks=(7, 8, 9, 10)):
    return weekly.build_summary("https://api", [[M1, S1], [M2]], list(weeks),
                                post=post, get_json=get_json)


def test_each_week_from_one_read_matches_its_own_report():
    reports = {r.week: r for r in all_weeks().reports}
    alone = report()
    together = reports[9]
    assert together.spent == pytest.approx(alone.spent)
    assert together.volume == pytest.approx(alone.volume)
    assert (together.fees, together.price, together.funding) == pytest.approx(
        (alone.fees, alone.price, alone.funding))
    assert together.points == alone.points
    assert reports[10].volume == pytest.approx(200.0), "M2's trades after week 9 land in week 10"


def test_history_is_read_once_for_every_week():
    reads = []

    def counting(body):
        reads.append(body["type"])
        return post(body)

    weekly.build_summary("https://api", [[M1, S1], [M2]], [7, 8, 9, 10],
                         post=counting, get_json=get_json)
    assert reads.count("fills") == 3, "once per account, not once per week"


def test_the_summary_adds_every_week_up():
    summary = all_weeks()
    reports = summary.reports
    assert summary.whole.spent == pytest.approx(sum(r.spent for r in reports))
    assert summary.points == pytest.approx(sum(r.total_points for r in reports))
    assert [r.week for r in summary.active] == [8, 9, 10], "week 7 traded nothing, paid nothing"
    lines = "\n".join(weekly.render_summary(summary))
    assert "Weeks 7-10: Oct 17 -> Nov 14 UTC, 3 with trading or AURA" in lines
    assert "per AURA" in lines and "per $1M" in lines
    assert "Per week" in lines and "average of 3 active" in lines
    assert "\n   9 " in lines, "a line for week 9"


def test_a_quiet_week_is_left_out_of_the_average():
    summary = all_weeks((9,))
    summary.reports.insert(0, weekly.WeekReport(week=1, start=START, end=END))
    assert [r.week for r in summary.active] == [9]
    assert "1 with trading or AURA" in "\n".join(weekly.render_summary(summary))


class AllWeeks(Weekly):
    def __init__(self, tmp_path, **kwargs):
        super().__init__(tmp_path, **kwargs)
        self.asked = []

        def build_all(config, trees, weeks):
            self.asked.append((trees, list(weeks)))
            return all_weeks((8, 9))

        self.c.reports_fn = build_all


async def test_the_button_sends_the_average_across_every_week(tmp_path):
    h = AllWeeks(tmp_path, now=dt.datetime(2026, 12, 6, 9, 0, tzinfo=UTC))
    reply = await h.say("📅 Weekly report")
    await h.finished()
    started = await h.c.press(button(reply, "📊 Avg cost, all weeks"))
    assert "Weeks 1-13" in started.text
    await h.finished()
    assert h.asked == [([[M1, S1], [M2]], list(range(1, 14)))]
    sent = h.sent[-1]
    assert sent.startswith("📊 <b>Average cost, all weeks</b>") and "per AURA" in sent


async def test_week_all_asks_for_it_too_and_twice_is_once(tmp_path):
    h = AllWeeks(tmp_path)
    first = await h.say("/week all")
    assert "⏳" in first.text
    assert "already being put together" in (await h.say("/week all")).text
    await h.finished()
    assert len(h.asked) == 1


async def test_status_offers_this_weeks_cost_so_far(tmp_path):
    h = Weekly(tmp_path, now=dt.datetime(2026, 11, 4, 9, 0, tzinfo=UTC))
    status = await h.say("📊 Status")
    started = await h.c.press(button(status, "💸 Cost, this week"))
    assert "Week 9" in started.text and "to now" in started.text
    # Still a Status answer: its buttons stay under it.
    assert button(started, "🔄 Refresh") == "refresh:status"
    assert "already being put together" in (await h.c.press("costweek:")).text
    await h.finished()
    # Week 8 is the last finished one on Nov 4, so week 9 is the one running.
    assert h.built == [([[M1, S1], [M2]], 9)]
    sent = h.sent[-1]
    assert sent.startswith("💸 <b>Cost, week 9 so far</b>") and "UTC -> now" in sent
    assert "spread/slippage" in sent and "AURA" not in sent


async def test_the_button_under_an_older_status_still_answers(tmp_path):
    h = Weekly(tmp_path, now=dt.datetime(2026, 11, 4, 9, 0, tzinfo=UTC))
    assert "Week 9" in (await h.c.press("costall:")).text


# -- the exchange keeps only each account's latest trades ----------------------------

NEW = "Nnnn3333"
CUT = START + 3 * DAY  # the oldest trade the exchange still returns


def lifetime_post(opened, later=(), older=(), funding=(), closed=()):
    """An account opened at `opened` that paid $10 fees and $1 spread in all;
    the exchange returns only its trades from CUT on ($2 of the fees)."""
    def answer(body):
        user, kind = body["user"], body["type"]
        assert user == NEW
        if kind == "fullAccount":
            return {"fullAccount": {"margin": {
                "totalMargin": 489.0, "unrealizedPnl": 0.0, "fees": -10.0,
                "realizedPnl": -1.0, "funding": 0.0}, "positions": []}}
        rows = {
            "fills": [*later,
                      fill(NEW, False, 10.0, 100.0, -1.0, CUT + DAY, 2),
                      fill(NEW, True, 10.0, 100.0, -1.0, CUT, 1),
                      *older],
            "fundingHistory": list(funding),
            "positions": list(closed),
            "activityHistory": [{"from": OUTSIDE, "to": NEW, "amount": 500.0,
                                 "status": "completed", "timestamp": ns(opened)}],
        }[kind]
        return {"data": rows, "page": {"nextCursor": None}}
    return answer


def cut_report(opened, later=(), week=9, saved_in=None, **more):
    return weekly.build_report("https://api", [[NEW]], week, post=lifetime_post(opened, later, **more),
                               get_json=get_json, saved_in=saved_in)


def test_an_account_opened_this_week_counts_from_its_own_totals():
    r = cut_report(START + DAY)
    assert r.fees == pytest.approx(10.0) and r.price == pytest.approx(1.0)
    # $2,000 read for $2 of fees: the $10 paid stands for $10,000.
    assert r.volume == pytest.approx(10_000.0)
    assert r.balance_start == 0.0 and r.spent == pytest.approx(11.0)
    # No note about it: only the volume, worked out, is marked.
    assert not r.caveats and r.volume_estimated
    assert "Volume    ~$10,000" in "\n".join(weekly.render(r))


def test_trades_after_the_week_are_taken_off_its_totals():
    later = [fill(NEW, True, 1.0, 100.0, -0.5, END + DAY, 3)]
    r = cut_report(START + DAY, later)
    assert r.fees == pytest.approx(9.5)
    # $2,100 read for $2.50 of fees: the $10 paid stands for $8,400, less the
    # $100 traded after the week.
    assert r.volume == pytest.approx(8_300.0)


def test_an_older_account_cut_short_is_flagged_a_lower_bound():
    r = cut_report(START - 30 * DAY)
    assert r.fees == pytest.approx(2.0) and r.missing == [NEW]
    lines = "\n".join(weekly.render(r))
    # The end is known, every trade since then being read; the start is not.
    assert "Balance   not known -> $489.00" in lines
    assert "Spent     at least $2.00" in lines and "Volume    at least $2,000" in lines
    assert "no longer returns the trades of Nnnn33 before Nov 03 13:00 UTC" in lines
    # Hedged accounts are cut at different moments: a spread out of that is noise.
    assert "spread/slippage not known" in lines
    assert "per AURA" not in lines and "bps" not in lines, "a rate out of half the spend is wrong"


def test_a_week_with_none_of_its_trades_left_is_not_known_rather_than_free():
    r = weekly.build_report("https://api", [[NEW]], 8, post=lifetime_post(START - 30 * DAY),
                            get_json=get_json)
    lines = weekly.render(r)
    assert "Balance   not known -> not known  (1 accounts)" in lines
    assert "Spent     not known" in lines and "Volume    not known" in lines
    assert not any("$" in line or "per AURA" in line or "positions were open" in line for line in lines)


OLD = START - 30 * DAY
# Seen live: the exchange returned the latest few thousand trades, and
# right after them two from a month before.
STRAY = [fill(NEW, True, 0.1, 100.0, -0.01, START - 20 * DAY, 90)]
# Held 5 at one payment and nothing at the next, with no trade in between read.
HELD = [{"symbol": "NVDA-USD", "size": size, "payment": 0.0, "markPrice": 100.0, "timestamp": ns(when)}
        for size, when in ((5.0, START + DAY), (0.0, START + 2 * DAY))]


def test_a_stray_old_trade_does_not_make_the_history_whole():
    r = cut_report(OLD, older=STRAY, funding=HELD)
    assert r.missing == [NEW] and not r.start_known and r.end_known
    lines = "\n".join(weekly.render(r))
    assert "Spent     at least $2.00" in lines and "before Nov 03 13:00 UTC" in lines


def test_payments_the_trades_account_for_are_no_hole():
    # Ten held from CUT to a day later, as the trades say; read back to CUT.
    held = [{**HELD[0], "size": 10.0, "timestamp": ns(CUT + dt.timedelta(hours=1))},
            {**HELD[0], "size": 10.0, "timestamp": ns(CUT + dt.timedelta(hours=2))}]
    trades = lifetime_post(OLD)({"type": "fills", "user": NEW})["data"]
    assert weekly._hole_end(trades, held, NEW) == 0.0
    assert weekly._hole_end(trades, [*held, HELD[1]], NEW) == 0.0
    # Held before the trades begin and next, days later, after they end: they
    # are whole from their first on, not from that later payment.
    late = {**HELD[1], "timestamp": ns(CUT + 3 * DAY)}
    assert weekly._hole_end(trades, [HELD[0], late], NEW) == CUT.timestamp()


def closed(when, fees, result, amount=10.0, price=100.0):
    return {"symbol": "NVDA-USD", "quantity": -amount, "totalVolume": 2 * amount, "avgOpenPrice": price,
            "avgClosePrice": price, "fees": -fees, "realizedPnl": -result, "funding": 0.0,
            "openTime": ns(when - dt.timedelta(minutes=5)), "closeTime": ns(when)}


# All ten dollars of fees: 3 before the week, 6 in it, 1 after.
CLOSED = [closed(END + DAY, 1.0, 0.1), closed(CUT, 4.0, 0.3, 20.0), closed(START + DAY, 2.0, 0.2),
          closed(START - DAY, 3.0, 0.4)]


@pytest.mark.parametrize("older", [[], STRAY])
def test_closed_positions_stand_in_for_missing_trades(older, tmp_path):
    # A volume saved while the hole was not noticed does not count either.
    path = tmp_path / "week_totals.json"
    path.write_text(json.dumps({"9": {NEW: {"fees": 9.0, "price": 0.9, "funding": 0.0, "volume": 7.0}}}))
    r = cut_report(OLD, older=older, closed=CLOSED, saved_in=str(path))
    assert (r.fees, r.price, r.spent) == pytest.approx((6.0, 0.5, 6.5))
    assert r.volume == pytest.approx(6_000.0) and not r.volume_estimated
    assert not r.missing and not r.caveats
    assert (r.balance_start, r.balance_end) == pytest.approx((496.6, 490.1))
    before = cut_report(OLD, older=older, closed=CLOSED, week=8)
    assert (before.fees, before.spent) == pytest.approx((3.0, 3.4))
    assert before.balance_end == pytest.approx(496.6)


def test_closed_positions_that_do_not_reach_the_weeks_start_are_not_used():
    assert cut_report(OLD, closed=CLOSED[:-1]).missing == [NEW]


# A busy account: some of its closed positions are gone too, but only from
# before the week. $1 of fees short of the lifetime total.
BUSY = [*CLOSED[1:-1], closed(START - DAY, 3.0, 0.4)]


def held(when, size):
    return {"symbol": "NVDA-USD", "size": size, "markPrice": 100.0, "payment": 0.0, "timestamp": ns(when)}


def test_a_busy_accounts_week_is_counted_from_the_closed_positions_it_has():
    r = cut_report(OLD, closed=BUSY)
    assert (r.fees, r.price) == pytest.approx((6.0, 0.5)) and r.volume == pytest.approx(6_000.0)
    assert not r.missing and not r.volume_estimated
    # The week before it reaches past the oldest of them.
    assert cut_report(OLD, closed=BUSY, week=8).missing == [NEW]


def test_a_position_that_turned_round_with_no_close_between_is_a_hole():
    turned = [held(START + 2 * DAY, -5.0), held(START + 2 * DAY - dt.timedelta(hours=1), 5.0)]
    assert cut_report(OLD, closed=BUSY, funding=turned).missing == [NEW]
    # Closed in between, it is none.
    around = [held(START + 2 * DAY, -5.0), held(START + dt.timedelta(hours=1), 5.0)]
    assert not cut_report(OLD, closed=BUSY, funding=around).missing


def test_a_read_that_fails_for_a_moment_is_tried_again(monkeypatch):
    answers = [requests.ConnectionError("reset"), requests.ConnectionError("reset"), {"data": []}]

    def send(url, json, timeout):
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return types.SimpleNamespace(raise_for_status=lambda: None, json=lambda: answer)

    monkeypatch.setattr(weekly.requests, "post", send)
    monkeypatch.setattr("bulkdn.retry._backoff", lambda *a: 0.0)
    assert weekly._default_post("https://api")({"type": "fills"}) == {"data": []}


def ask(week, path, opened=START - 30 * DAY):
    return weekly.build_report("https://api", [[NEW]], week, post=lifetime_post(opened),
                               get_json=get_json, saved_in=str(path))


def test_the_totals_saved_at_a_weeks_end_stand_in_for_its_trades(tmp_path):
    path = tmp_path / "week_totals.json"
    path.write_text(json.dumps({"7": {NEW: {"fees": 1.0, "price": 0.25, "funding": 0.0}},
                                "8": {NEW: {"fees": 4.0, "price": 0.5, "funding": 0.0}}}))
    # Week 8: both ends saved, not one of its trades left.
    r = ask(8, path)
    assert (r.fees, r.price, r.spent) == pytest.approx((3.0, 0.25, 3.25))
    assert r.volume == pytest.approx(3_000.0) and r.volume_estimated and not r.caveats
    assert (r.balance_start, r.balance_end) == pytest.approx((498.75, 495.5))
    # Week 9: its start saved, its end worked back from today.
    r = ask(9, path)
    assert (r.fees, r.price, r.spent) == pytest.approx((6.0, 0.5, 6.5))
    assert not r.missing and r.balance_end == pytest.approx(489.0)


def test_a_weeks_saved_volume_stands_and_the_rest_is_estimated(tmp_path):
    path = tmp_path / "week_totals.json"
    path.write_text(json.dumps({"7": {NEW: {"fees": 1.0, "price": 0.25, "funding": 0.0}},
                                "8": {NEW: {"fees": 4.0, "price": 0.5, "funding": 0.0, "volume": 3_333.0}}}))
    assert ask(8, path).volume == pytest.approx(3_333.0)
    assert ask(9, path).volume == pytest.approx(6_000.0), "week 9's is its own"
    whole = weekly.build_summary("https://api", [[NEW]], [8, 9], get_json=get_json, saved_in=str(path),
                                 post=lifetime_post(START - 30 * DAY)).whole
    assert whole.volume == pytest.approx(9_333.0)


def test_the_weeks_volume_is_saved_with_its_totals(tmp_path):
    path = tmp_path / "week_totals.json"
    path.write_text(json.dumps({"8": {NEW: {"fees": 4.0, "price": 0.5, "funding": 0.0}}}))
    later = [fill(NEW, True, 1.0, 100.0, -0.5, END + DAY, 3)]
    weekly.keep_totals("https://api", [[NEW]], 9, str(path), get_json=get_json,
                       post=lifetime_post(START - 30 * DAY, later))
    # $2,000 of it read, for $2 of its $5.50 of fees; the rest at the rate of
    # every trade read, $2,100 for $2.50. The $100 after the week is not its own.
    assert weekly.load_totals(str(path))[9][NEW]["volume"] == pytest.approx(2_000 + 3.5 * 840)


def test_an_account_with_every_trade_still_there_is_saved_too(tmp_path):
    path = tmp_path / "week_totals.json"
    paid = [fill(NEW, True, 40.0, 100.0, -4.0, START + DAY, 5), fill(NEW, False, 40.0, 100.0, -4.0, START + DAY, 4)]
    weekly.keep_totals("https://api", [[NEW]], 9, str(path), get_json=get_json,
                       post=lifetime_post(START - 30 * DAY, older=paid))
    saved = weekly.load_totals(str(path))[9][NEW]
    assert saved["fees"] == pytest.approx(10.0) and saved["volume"] == pytest.approx(10_000.0)


def test_the_totals_are_saved_as_they_were_at_the_weeks_end(tmp_path):
    path = tmp_path / "week_totals.json"
    later = [fill(NEW, True, 1.0, 200.5, -0.5, END + DAY, 3)]

    def keep(week, answer):
        weekly.keep_totals("https://api", [[NEW]], week, str(path), post=answer, get_json=get_json)

    keep(9, lifetime_post(START - 30 * DAY, later))
    saved = weekly.load_totals(str(path))[9][NEW]
    # Bought at 200.5 after the end, worth 200 now: that half dollar is not week 9's.
    assert saved == pytest.approx({"fees": 9.5, "price": 0.5, "funding": 0.0})
    keep(9, None)  # already there: not read again
    # Too late for week 8: its later trades are partly gone, so nothing is made up.
    keep(8, lifetime_post(START - 30 * DAY))
    assert weekly.load_totals(str(path)) == {8: {}, 9: {NEW: saved}}


@pytest.mark.parametrize("text", ["", "[]", '{"8": {"Nnnn3333": {"fees": 1}}}', '{"x": {}}'])
def test_a_damaged_totals_file_is_as_good_as_none(tmp_path, text):
    path = tmp_path / "week_totals.json"
    path.write_text(text)
    assert weekly.load_totals(str(path)) == {}
    assert ask(9, path).missing == [NEW]


def test_the_all_weeks_total_holds_where_a_week_does_not():
    summary = weekly.build_summary("https://api", [[NEW]], [7, 8, 9], get_json=get_json,
                                   post=lifetime_post(START - 10 * DAY))
    assert [bool(r.missing) for r in summary.reports] == [True, True, True]
    assert summary.whole.spent == pytest.approx(11.0) and not summary.whole.missing
    lines = "\n".join(weekly.render_summary(summary))
    assert "Spent     $11.00" in lines and "Volume    ~$10,000" in lines
    assert "the totals above include them" in lines and "\n   8         ?" in lines


def test_an_all_weeks_total_that_cannot_be_told_is_at_least():
    summary = weekly.build_summary("https://api", [[NEW]], [8, 9], get_json=get_json,
                                   post=lifetime_post(START - 30 * DAY))
    lines = "\n".join(weekly.render_summary(summary))
    assert "Spent     at least $2.00" in lines and "Volume    at least $2,000\n" in lines
    assert "include them" not in lines and "Cost " not in lines


async def test_each_weeks_totals_are_saved_once_with_the_switch_off(tmp_path):
    h = Weekly(tmp_path)
    kept = []
    h.c.totals_fn = lambda config, trees, week: kept.append((trees, week))
    await h.c._keep_totals()
    await h.c._keep_totals()
    assert kept == [([[M1, S1], [M2]], 9)] and not h.sent
    h.now_utc += 7 * DAY
    await h.c._keep_totals()
    assert [week for _, week in kept] == [9, 10]


async def test_totals_that_could_not_be_saved_are_asked_for_again(tmp_path):
    h = Weekly(tmp_path)
    h.c.totals_fn = lambda *args: (_ for _ in ()).throw(ConnectionError("down"))
    with pytest.raises(ConnectionError):
        await h.c._keep_totals()
    kept = []
    h.c.totals_fn = lambda config, trees, week: kept.append(week)
    await h.c._keep_totals()
    assert kept == [9]


def test_a_whole_history_is_not_flagged():
    r = report()
    assert not r.missing and not r.volume_estimated
    assert "Volume    $" in "\n".join(weekly.render(r))


def test_the_week_in_progress_ends_the_summary_at_now():
    summary = all_weeks((9,))
    assert "-> now," in weekly.render_summary(summary, now=START + 2 * DAY)[0]
    assert f"-> {END:%b %d} UTC," in weekly.render_summary(summary, now=END + DAY)[0]
