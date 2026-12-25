"""The weekly report: what one AURA week cost, and the AURA it earned.

An AURA week runs Saturday 13:00 UTC to Saturday 13:00 UTC, and its points
are paid at the end of it. The report takes every account under every key,
reconstructs the total balance at both ends of the week, and says:

    spent = balance at the start + money that came in from outside
            - balance at the end

The exchange keeps no balance history, so both balances are worked back from
today's: everything that moved a balance after a moment -- fees, the cash of
each trade, funding, transfers -- is taken back off. A position open at a
boundary is valued at today's price; the pool is hedged, so across all the
accounts that position is dust and the price barely matters. Transfers
between the operator's own accounts cancel out in the total; only money from
or to a wallet outside the set counts as coming in or going out.

The same week's points are read from the AURA indexer per master: the
`mainnet_week<N>_*` categories, which is how the indexer files a week's
payout. A sub-account's trading is credited to its master.

Both are read from public, unsigned endpoints. Nothing here signs or trades.

The exchange returns only each account's latest few thousand trades, so within
days a busy account's week can no longer be worked back from them. Its closed
positions are kept the same way but are far fewer, each with its own fees and
result, so they go back further and stand in for the trades (`_closed_from`).
For an account with too many of those as well, the bot saves its lifetime
totals (`_lifetime`) at each week's end (`keep_totals`): the difference between
two of those is a week, with or without its trades. A week with none of these is
reported as not known, never as a figure.

What a position held with no hedge on any of the accounts made or lost is a bet
on the price, not a cost of trading, so it is told apart from the spread and
left out of what was spent (`_unhedged_in`).
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import os
import threading
import time
from bisect import bisect_right
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

import requests

from . import wire
from .fees import Realised
from .marketdata import epoch_seconds
from .referral import INDEXER_URL
from .retry import describe, retry

log = logging.getLogger(__name__)

UTC = dt.timezone.utc
# Mainnet AURA week 1 began here. Counted from the indexer's own week labels:
# week 9 is the week paid on Saturday 2026-11-07, and every earlier label falls
# on the week its trading happened in.
WEEK_ONE_STARTS = dt.datetime(2026, 9, 5, 13, 0, tzinfo=UTC)
WEEK = dt.timedelta(days=7)
# The Challenger Series numbers its weeks from 1, and its week 1 was paid with
# mainnet week 7 (Oct 17 to 24, 2026, the Taker Volume Gauntlet).
CHALLENGER_OFFSET = 6
# Pages of one history read before it is called incomplete.
MAX_PAGES = 40
# For the summary across every week, which reads from week 1 on.
ALL_WEEKS_PAGES = 400
PAGE_ROWS = 1000
# Below this a difference between two dollar sums is rounding.
CENT = 0.01
# More than opening a position ever costs, as a share of it.
OPENING_FEE = 0.001
# How often one read is tried, and the first wait, doubled each time. The
# exchange answers 429 to a burst, and a report of many accounts is one.
TRIES = 6
RETRY_WAIT_S = 1.0
COSTS = ("fees", "price", "funding")
# Saved with a week's totals, each for that week alone.
OF_THE_WEEK = ("volume", "unhedged")
# A position is unhedged when, for longer than this and for most of its life,
# the other accounts held less than HEDGED_SHARE of it the other way. A bot's
# own hedge follows within seconds, and what those seconds cost is slippage.
UNHEDGED_S = 60.0
HEDGED_SHARE = 0.5

Post = Callable[[dict], Any]
GetJson = Callable[[str], Any]


def week_window(week: int) -> tuple[dt.datetime, dt.datetime]:
    """Start and end of AURA week `week`, in UTC."""
    start = WEEK_ONE_STARTS + WEEK * (week - 1)
    return start, start + WEEK


def last_finished_week(now: dt.datetime) -> int:
    """The newest week whose payout time has passed."""
    return max(1, (now - WEEK_ONE_STARTS) // WEEK)


@dataclass
class WeekReport:
    week: int
    start: dt.datetime
    end: dt.datetime
    accounts: int = 0
    balance_start: float = 0.0
    balance_end: float = 0.0
    # Money from wallets outside the set, minus money sent to them.
    external_net: float = 0.0
    # Inside the week; each a cost as a positive number.
    fees: float = 0.0
    price: float = 0.0
    funding: float = 0.0
    # What positions with no hedge made on price, a profit as a positive number.
    # In the balance, but neither in `price` nor in `spent`.
    unhedged: float = 0.0
    volume: float = 0.0
    # Part of the volume worked out from fees, the trades being cut short.
    volume_estimated: bool = False
    # master pubkey -> {category: points} for this week.
    points: dict[str, dict[str, float]] = field(default_factory=dict)
    caveats: list[str] = field(default_factory=list)
    # False when some account's balance at that end cannot be told.
    start_known: bool = True
    end_known: bool = True
    # Accounts whose trades in the week cannot all be read, with no totals to
    # stand in for them. Fees and volume are then a lower bound, and `price` is
    # nothing at all: each account's trades begin at a moment of its own, so
    # half of a hedge is in it without the other half.
    missing: list[str] = field(default_factory=list)

    @property
    def spent(self) -> float:
        if self.missing:
            return self.fees + self.funding
        return self.balance_start + self.external_net + self.unhedged - self.balance_end

    @property
    def total_points(self) -> float:
        return sum(sum(cats.values()) for cats in self.points.values())


def _default_post(base_url: str) -> Post:
    @retry("weekly report", attempts=TRIES, delay=RETRY_WAIT_S)
    def post(body: dict) -> Any:
        response = requests.post(f"{base_url}/account", json=body, timeout=30)
        response.raise_for_status()
        return response.json()

    return post


@retry("weekly report", attempts=TRIES, delay=RETRY_WAIT_S)
def _default_get(url: str) -> Any:
    response = requests.get(url, timeout=30)
    response.raise_for_status()
    return response.json()


def _when(row: dict) -> float | None:
    value = row.get("timestamp")
    if value is None:
        return None
    try:
        return epoch_seconds(float(value))
    except (TypeError, ValueError):
        return None


def rows_since(
    post: Post, kind: str, user: str, since: float, max_pages: int = MAX_PAGES
) -> tuple[list[dict], bool]:
    """Every `kind` history row of `user` from `since` on. (rows, complete)."""
    rows, complete, _more = _read_rows(post, kind, user, since, max_pages)
    return _since(rows, since), complete


def _read_rows(
    post: Post, kind: str, user: str, since: float, max_pages: int
) -> tuple[list[dict], bool, bool]:
    """(every row read, some of them older than `since`; complete; more).

    `complete`: the read ended on its own, not at `max_pages`. `more`: it ended
    before the exchange ran out of rows.
    """
    rows: list[dict] = []
    cursor = None
    for _ in range(max_pages):
        body: dict = {"type": kind, "user": user, "limit": PAGE_ROWS}
        if cursor:
            body["cursor"] = cursor
        page, cursor = wire.page(post(body))
        rows += page
        times = [t for t in (_when(row) for row in page) if t is not None]
        if times and min(times) < since:
            return rows, True, bool(cursor)
        if not cursor or not page:
            return rows, True, False
    return rows, False, True


def _since(rows: list[dict], since: float) -> list[dict]:
    return [row for row in rows if (_when(row) or 0.0) >= since]


def _between(rows: list[dict], start: float, end: float) -> list[dict]:
    return [row for row in rows if start <= (_when(row) or 0.0) <= end]


def _after(rows: list[dict], moment: float) -> list[dict]:
    return [row for row in rows if (_when(row) or 0.0) > moment]


def _transfers(rows: list[dict], user: str) -> float:
    """What these activity rows added to `user`'s balance."""
    total = 0.0
    for row in rows:
        if str(row.get("status", "completed")).lower() not in ("completed", "complete", "success"):
            continue
        amount = float(row.get("amount") or 0.0)
        if row.get("to") == user:
            total += amount
        if row.get("from") == user:
            total -= amount
    return total


def _lifetime(account: dict) -> dict[str, float]:
    """What the account has paid since it was opened, each a cost as a positive
    number: fees, the price result of its trades (open ones at today's price)
    and funding. The exchange keeps these totals itself, so they hold even when
    its trade history has been cut short."""
    margin = account.get("margin") or {}

    def number(key: str) -> float:
        try:
            return float(margin.get(key) or 0.0)
        except (TypeError, ValueError):
            return 0.0

    return {
        "fees": -number("fees"),
        "price": -(number("realizedPnl") + number("unrealizedPnl")),
        "funding": -number("funding"),
    }


def lifetime_fees(base_url: str, users: list[str], *, post: Post | None = None) -> float:
    """What these accounts have paid in fees since they were opened."""
    post = post or _default_post(base_url)
    return sum(
        _lifetime(wire.unwrap_full_account(post({"type": "fullAccount", "user": user})))["fees"]
        for user in users
    )


def _opened(activity: list[dict]) -> float | None:
    """When the account first had money: its oldest transfer."""
    times = [t for t in (_when(row) for row in activity) if t is not None]
    return min(times) if times else None


def _equity(account: dict) -> float:
    margin = account.get("margin") or {}
    return float(margin.get("totalMargin") or 0.0) + float(margin.get("unrealizedPnl") or 0.0)


def _price(get_json: GetJson, base_url: str, symbol: str) -> float:
    try:
        ticker = get_json(f"{base_url}/ticker/{symbol}")
        return float(ticker.get("markPrice") or ticker.get("lastPrice") or 0.0)
    except Exception as exc:  # noqa: BLE001 - one price is not worth the report
        log.warning("weekly report: no price for %s: %s", symbol, describe(exc))
        return 0.0


@dataclass
class Position:
    """One position of one account, from opening to close. Still open: no end."""

    symbol: str
    opened: float
    closed: float
    # The largest it was, signed.
    size: float
    # Made on price, fees excluded; at today's price if it is still open.
    result: float
    hedged: bool = True


@dataclass
class History:
    """Every account's history from one moment on, read once.

    One read serves any number of weeks: a week's figures are worked out of
    it, so the summary across every week reads each account's history once
    rather than once per week.
    """

    since: float
    trees: list[list[str]]
    read_at: float = field(default_factory=time.time)
    # (user, its tree's accounts, the account now, fills, funding, activity)
    per_account: list[tuple] = field(default_factory=list)
    prices: dict[str, float] = field(default_factory=dict)
    # master pubkey -> the indexer's categories for it, or None if unread.
    categories: dict[str, dict | None] = field(default_factory=dict)
    caveats: list[str] = field(default_factory=list)
    # Accounts some of whose trades did not come back, and the moment from which
    # all of them did (see `_all_read_from`). Any other account's are all here.
    reads_from: dict[str, float] = field(default_factory=dict)
    # Their closed positions, and the moment from which all of those came back:
    # 0 when they add up to the lifetime fees, and then they are used instead of
    # the trades even where those were read, being checked to the cent.
    closed: dict[str, list[dict]] = field(default_factory=dict)
    closed_from: dict[str, float] = field(default_factory=dict)
    # When each account was opened, if its whole transfer history was read.
    opened: dict[str, float | None] = field(default_factory=dict)
    # week -> account -> its lifetime totals when that week ended, and, as
    # "volume", what it traded in that week alone (the exchange keeps no total).
    # "unhedged" is likewise that week's alone.
    saved: dict[int, dict[str, dict[str, float]]] = field(default_factory=dict)
    # Every account's positions, and the moment from which all are here.
    positions: dict[str, list[Position]] = field(default_factory=dict)
    positions_from: dict[str, float] = field(default_factory=dict)

    @property
    def everyone(self) -> set[str]:
        return {pubkey for tree in self.trees for pubkey in tree}


def read_history(
    base_url: str,
    trees: Sequence[Sequence[str]],
    since: float,
    *,
    post: Post | None = None,
    get_json: GetJson = _default_get,
    indexer_url: str = INDEXER_URL,
    max_pages: int = MAX_PAGES,
    saved: dict[int, dict[str, dict[str, float]]] | None = None,
) -> History:
    """Every account's trades, funding and transfers from `since`, prices, AURA."""
    post = post or _default_post(base_url)
    history = History(since=since, read_at=time.time(), trees=[list(tree) for tree in trees], saved=saved or {})
    symbols: set[str] = set()
    for tree in trees:
        kin = set(tree)
        for user in tree:
            account = wire.unwrap_full_account(post({"type": "fullAccount", "user": user}))
            read, _full, more = _read_rows(post, "fills", user, since, max_pages)
            fills = _since(read, since)
            funding, full_funding = rows_since(post, "fundingHistory", user, since, max_pages)
            # From the very first, which is short (transfers only): the oldest
            # row says when the account was opened.
            activity, full_activity = rows_since(post, "activityHistory", user, 0.0, max_pages)
            history.opened[user] = _opened(activity) if full_activity else None
            read_from = _all_read_from(account, read, more, funding, user, since)
            if read_from is not None:
                history.reads_from[user] = read_from
                closed, _full, _more = _read_rows(post, "positions", user, 0.0, max_pages)
                history.closed[user] = closed
                history.closed_from[user] = _closed_from(account, closed, funding)
            else:
                closed = _closed_or_none(post, user, max_pages)
            if closed is not None:
                history.positions[user] = _positions(account, closed, fills)
                history.positions_from[user] = _closed_from(account, closed, funding)
            if not (full_funding and full_activity):
                history.caveats.append(
                    f"{user[:6]}: history longer than this report reads -- figures are a lower bound"
                )
            for row in fills:
                symbol = row.get("symbol") or row.get("sym")
                if symbol:
                    symbols.add(symbol)
            history.per_account.append((user, kin, account, fills, funding, activity))

    _mark_unhedged(history.positions, history.read_at)
    history.prices = {symbol: _price(get_json, base_url, symbol) for symbol in sorted(symbols)}
    for tree in trees:
        master = tree[0]
        try:
            body = get_json(f"{indexer_url}/{master}")
        except Exception as exc:  # noqa: BLE001 - spend is still worth reporting
            history.caveats.append(f"{master[:6]}: AURA not read ({describe(exc)})")
            history.categories[master] = None
            continue
        history.categories[master] = body.get("categories") or {}
    return history


def _all_read_from(
    account: dict, read: list[dict], more: bool, funding: list[dict], user: str, since: float
) -> float | None:
    """The moment from which every trade of the account is in `read`, or None
    when every one from `since` on is.

    The exchange keeps only each account's latest few thousand trades and says
    no more pages when it runs out of them. A row older than `since` does not
    prove that nothing is missing after it: a few much older trades can follow
    the kept ones (seen live: two from a month before), with weeks of trading
    missing in between. Only a read that stopped with more to come is whole for
    certain; at the end of what is kept, the account's own lifetime fees tell
    whether anything is missing.
    """
    if more and read and _oldest(read) < since:
        return None
    if _lifetime(account)["fees"] - -_own_fees(read, user).fees_usd <= CENT:
        return None
    if not read:
        return float("inf")
    return max(_oldest(read), _hole_end(read, funding, user))


def _hole_end(fills: list[dict], funding: list[dict], user: str) -> float:
    """The first trade after the latest stretch with some missing; 0 if none is.

    Each funding payment says how much was held when it was paid, and between
    two of them the trades must account for the change. Where they do not, the
    trades missing begin after the first of the two; the second can be days
    later, in a market seldom held, so it says nothing about where they end.
    """
    by_symbol: dict[str, list[tuple[float, float, float]]] = {}
    for row in funding:
        when = _when(row)
        if when is None or row.get("size") is None:
            continue
        by_symbol.setdefault(row.get("symbol") or "", []).append(
            (when, float(row["size"]), float(row.get("markPrice") or 0.0)))
    latest = None
    for symbol, held in by_symbol.items():
        trades = [row for row in fills if (row.get("symbol") or row.get("sym")) == symbol]
        held.sort()
        for (t0, size0, _), (t1, size1, price) in zip(held, held[1:], strict=False):
            between = [row for row in trades if t0 < (_when(row) or 0.0) <= t1]
            traded = _own_fees(between, user).base_by_symbol.get(symbol, 0.0)
            if abs(size1 - size0 - traded) * price >= 1.0:
                latest = max(latest or t0, t0)
    if latest is None:
        return 0.0
    return min((t for t in (_when(row) for row in fills) if t is not None and t > latest),
               default=float("inf"))


def _closed_from(account: dict, rows: list[dict], funding: list[dict]) -> float:
    """The moment from which every position the account closed is in `rows`.

    Kept like the trades, only the latest few thousand. 0, always, when their
    fees add up to the account's lifetime fees, less what opening the positions
    it holds now has cost. Otherwise from the oldest of them on, unless the
    funding payments show one missing since: a long at one payment and a short
    at the next cannot be without a close in between.
    """
    if _lifetime(account)["fees"] - _closed_cost(rows, "fees") <= CENT + _held_usd(account) * OPENING_FEE:
        return 0.0
    if not rows:
        return float("inf")
    sides: dict[str, list[tuple[float, bool]]] = {}
    for row in funding:
        when, size = _when(row), float(row.get("size") or 0.0)
        if when is not None and abs(size) * float(row.get("markPrice") or 0.0) >= 1.0:
            sides.setdefault(row.get("symbol") or "", []).append((when, size > 0))
    start = min(_closed_at(row) for row in rows)
    latest = None
    for symbol, held in sides.items():
        closes = [_closed_at(row) for row in rows if row.get("symbol") == symbol]
        held.sort()
        for (t0, long0), (t1, long1) in zip(held, held[1:], strict=False):
            if t0 >= start and long0 != long1 and not any(t0 < t <= t1 for t in closes):
                latest = max(latest or t0, t0)
    if latest is None:
        return start
    return min((t for t in map(_closed_at, rows) if t > latest), default=float("inf"))


def _closed_or_none(post: Post, user: str, max_pages: int) -> list[dict] | None:
    """Closed positions wanted only to tell a hedge from a bet: not worth the report."""
    try:
        return _read_rows(post, "positions", user, 0.0, max_pages)[0]
    except Exception as exc:  # noqa: BLE001
        log.warning("weekly report: no closed positions of %s: %s", user[:6], describe(exc))
        return None


def _positions(account: dict, closed: list[dict], fills: list[dict]) -> list[Position]:
    """Every position of the account: the closed ones, and those open now."""
    found = [
        Position(row.get("symbol") or "", epoch_seconds(float(row.get("openTime") or 0.0)),
                 _closed_at(row), float(row.get("maxQuantity") or 0.0),
                 float(row.get("realizedPnl") or 0.0))
        for row in closed
    ]
    for row in account.get("positions") or []:
        symbol = row.get("symbol") or row.get("sym") or ""
        size = _held(account, symbol)
        if not size:
            continue
        # The exchange does not say when it was opened: by the first trade after
        # the one before it was closed.
        before = max((p.closed for p in found if p.symbol == symbol), default=0.0)
        opened = min((when for when in (_when(fill) for fill in fills
                                        if (fill.get("symbol") or fill.get("sym")) == symbol)
                      if when is not None and when > before), default=before)
        found.append(Position(symbol, opened, float("inf"), size,
                              float(row.get("unrealizedPnl") or 0.0) + float(row.get("realizedPnl") or 0.0)))
    return found


def _mark_unhedged(positions: dict[str, list[Position]], read_at: float) -> None:
    """Set `hedged` on every position, from what all the accounts held meanwhile.

    Up to `read_at`, when the first of them was read: they are read one after
    another, and a pair opened or closed in between shows only one of its sides.
    """
    # (symbol, long) -> how much of it was held in all, from each moment on.
    changes: dict[tuple[str, bool], list[tuple[float, float]]] = {}
    for position in (p for held in positions.values() for p in held):
        side = changes.setdefault((position.symbol, position.size > 0), [])
        side += [(position.opened, abs(position.size)), (position.closed, -abs(position.size))]
    totals: dict[tuple[str, bool], tuple[list[float], list[float]]] = {}
    for key, side in changes.items():
        side.sort()
        held, times, sizes = 0.0, [], []
        for when, change in side:
            held += change
            times.append(when)
            sizes.append(held)
        totals[key] = times, sizes
    for position in (p for held in positions.values() for p in held):
        start, end = position.opened, min(position.closed, read_at)
        times, sizes = totals.get((position.symbol, position.size < 0), ([], []))
        at, bare = bisect_right(times, start), 0.0
        while start < end:
            until = min(times[at], end) if at < len(times) else end
            if (sizes[at - 1] if at else 0.0) < HEDGED_SHARE * abs(position.size):
                bare += until - start
            start, at = until, at + 1
        position.hedged = bare <= max(UNHEDGED_S, (end - position.opened) / 2)


def _held_usd(account: dict) -> float:
    return sum(abs(float(p.get("notional") or 0.0)) for p in account.get("positions") or [])


def _closed_at(row: dict) -> float:
    return epoch_seconds(float(row.get("closeTime") or 0.0))


def _closed_cost(rows: list[dict], name: str) -> float:
    return -sum(float(row.get(name) or 0.0) for row in rows)


def _closed_volume(rows: list[dict]) -> float:
    """`totalVolume` is in the base asset, half of it traded each way."""
    return sum(
        abs(float(row.get("totalVolume") or 0.0)) / 2
        * (float(row.get("avgOpenPrice") or 0.0) + float(row.get("avgClosePrice") or 0.0))
        for row in rows
    )


def week_from(history: History, week: int) -> WeekReport:
    """One week's spend and points, worked out of `history`."""
    report = _span(history, week, week)
    for master, categories in history.categories.items():
        if categories is not None:
            report.points[master] = week_points(categories, week)
    return report


def _span(history: History, first: int, last: int) -> WeekReport:
    """What weeks `first` to `last` cost, as one stretch. Without the points."""
    start, end = week_window(first)[0], week_window(last)[1]
    t0, t1 = start.timestamp(), end.timestamp()
    report = WeekReport(week=last, start=start, end=end)
    everyone = history.everyone
    report.accounts = len(everyone)
    report.caveats = list(history.caveats)
    prices = history.prices

    seen: set = set()
    # The price result alone: cash in minus cash out on the trades, plus what
    # they left open, valued now. A cost is positive here.
    price = Realised()
    for user, kin, account, fills, funding, activity in history.per_account:
        for row in _between(activity, t0, t1):
            other = row.get("from") if row.get("to") == user else row.get("to")
            if other not in everyone:
                report.external_net += _transfers([row], user)
        inside = _between(fills, t0, t1)
        if not _reads_back_to(history, user, t0):
            before = _totals_at(history, user, account, fills, funding, first - 1)
            after = _totals_at(history, user, account, fills, funding, last)
            if before is not None and after is not None:
                cost = {name: after[name] - before[name] for name in COSTS}
                report.fees += cost["fees"]
                report.price += cost["price"]
                report.funding += cost["funding"]
                report.volume += _volume(history, user, account, fills, funding, first, last, cost["fees"])
                if history.closed_from[user] > t0:
                    # Fees and spread are exact; the volume is worked out, shown as "~".
                    report.volume_estimated = True
                continue
            report.missing.append(user)
        week_fills = Realised.from_fills(inside, kin, seen, user=user)
        report.fees += -week_fills.fees_usd
        report.volume += week_fills.volume_usd
        report.funding += -sum(float(r.get("payment") or 0.0) for r in _between(funding, t0, t1))
        price = price + Realised.from_fills(inside, kin, user=user)
    report.price += -price.price_result_usd(prices)
    if not report.missing:
        report.unhedged = sum(sum(_unhedged_in(history, week).values()) for week in range(first, last + 1))
        report.price += report.unhedged

    report.balance_start, report.start_known, held_start = _balance_at(history, first - 1)
    report.balance_end, report.end_known, held_end = _balance_at(history, last)
    for moment, net in (("start", held_start), ("end", held_end)):
        if net is not None:
            report.caveats.append(
                f"positions were open at the week's {moment} (net ${net:,.2f}); valued at today's price"
            )
    if report.missing:
        report.caveats.append(_missing_note(history, report.missing))
    return report


def _unhedged_in(history: History, week: int) -> dict[str, float]:
    """What each account's unhedged positions made on price in `week`. Empty
    when it cannot be told: one account's positions missing would make the
    others' look unhedged."""
    everyone = history.everyone
    if all(history.positions_from.get(user, float("inf")) <= _ended(week - 1) for user in everyone):
        return {
            user: _unhedged_until(history, user, account, fills, week)
            - _unhedged_until(history, user, account, fills, week - 1)
            for user, _kin, account, fills, *_ in history.per_account
        }
    saved = history.saved.get(week, {})
    if all("unhedged" in saved.get(user, {}) for user in everyone):
        return {user: saved[user]["unhedged"] for user in everyone}
    return {}


def _unhedged_until(history: History, user: str, account: dict, fills: list[dict], week: int) -> float:
    """What the account's unhedged positions had made when `week` ended, from
    some moment before. One open at that moment counts as `_totals_at` counts
    it: at today's price where the trades since were read, else not until closed.
    """
    moment = _ended(week)
    positions = history.positions[user]
    bets = [p for p in positions if not p.hedged]
    if not _reads_back_to(history, user, moment):
        return sum(p.result for p in bets if p.closed <= moment)
    made = sum(p.result for p in bets)
    for symbol in {p.symbol for p in bets if p.closed > moment}:
        since = [p for p in positions if p.symbol == symbol and p.closed > moment]
        whole = [p for p in since if p.opened >= moment and p.closed != float("inf")]
        # The one open at that moment, and the one open now: of these the
        # exchange does not say what they made since. The trades do, together.
        rest = [p for p in since if p not in whole]
        made -= sum(p.result for p in whole if not p.hedged)
        if all(p.hedged for p in rest):
            continue
        trades = [row for row in _after(fills, moment) if (row.get("symbol") or row.get("sym")) == symbol]
        left = _own_fees(trades, user).price_result_usd(history.prices) - sum(p.result for p in whole)
        if any(p.hedged for p in rest):  # one of each: the one open now is known
            current = sum(p.result for p in rest if p.closed == float("inf"))
            open_is_hedged = any(p.hedged for p in rest if p.closed == float("inf"))
            left = left - current if open_is_hedged else current
        made -= left
    return made


def _ended(week: int) -> float:
    """When `week` ended. Week 0 is the moment week 1 began."""
    return week_window(week)[1].timestamp()


def _balance_at(history: History, week: int) -> tuple[float, bool, float | None]:
    """Every account's balance when `week` ended: (total, known, open positions).

    Worked back from today's. The open positions' net value is None when there
    were none, or when some account's trades since then cannot all be read.
    """
    moment = _ended(week)
    total, known, traced = 0.0, True, True
    held_usd: float | None = None
    for user, kin, account, fills, funding, activity in history.per_account:
        moved = _transfers(_after(activity, moment), user)
        if _reads_back_to(history, user, moment):
            later = Realised.from_fills(_after(fills, moment), kin, user=user)
            moved += (
                later.fees_usd
                + later.price_result_usd(history.prices)
                + sum(float(r.get("payment") or 0.0) for r in _after(funding, moment))
            )
            for symbol, base in later.base_by_symbol.items():
                held = _held(account, symbol) - base
                price = history.prices.get(symbol, 0.0)
                if abs(held) * price >= 1.0:
                    held_usd = (held_usd or 0.0) + held * price
        else:
            traced = False
            then = _totals_at(history, user, account, fills, funding, week)
            if then is None:
                known = False
                continue
            now = _lifetime(account)
            moved -= sum(now[name] - then[name] for name in COSTS)
        total += _equity(account) - moved
    return total, known, held_usd if traced else None


def _own_fees(fills: list[dict], user: str) -> Realised:
    return Realised.from_fills(fills, {user}, user=user)


def _oldest(fills: list[dict]) -> float:
    return min(t for t in (_when(row) for row in fills) if t is not None)


def _reads_back_to(history: History, user: str, moment: float) -> bool:
    """Every trade of this account after `moment` came back."""
    if moment >= history.read_at:  # the week in progress: nothing is after it
        return True
    if history.closed_from.get(user) == 0.0:
        return False
    return history.reads_from.get(user, 0.0) <= moment


def _totals_at(
    history: History, user: str, account: dict, fills: list[dict], funding: list[dict], week: int
) -> dict[str, float] | None:
    """The account's lifetime totals when `week` ended; None if they cannot be told."""
    moment = _ended(week)
    if _reads_back_to(history, user, moment):
        now = _lifetime(account)
        later = _own_fees(_after(fills, moment), user)
        return {
            "fees": now["fees"] + later.fees_usd,
            "price": now["price"] + later.price_result_usd(history.prices),
            "funding": now["funding"] + sum(
                float(r.get("payment") or 0.0) for r in _after(funding, moment)),
        }
    opened = history.opened.get(user)
    if opened is not None and opened >= moment:
        return dict.fromkeys(COSTS, 0.0)
    if history.closed_from.get(user, float("inf")) <= moment:
        return _totals_from_closed(account, history.closed[user], funding, moment)
    return history.saved.get(week, {}).get(user)


def _totals_from_closed(
    account: dict, closed: list[dict], funding: list[dict], moment: float
) -> dict[str, float]:
    """The lifetime totals at `moment`, worked back over the positions closed
    since. One held across that moment counts where it was closed."""
    now = _lifetime(account)
    later = [row for row in closed if _closed_at(row) > moment]
    # What the positions held now cost to open, at the rate the others did.
    traded = _closed_volume(closed)
    opening = _held_usd(account) * _closed_cost(closed, "fees") / traded if traded else 0.0
    realized = -float((account.get("margin") or {}).get("realizedPnl") or 0.0)
    return {
        "fees": now["fees"] - opening - _closed_cost(later, "fees"),
        "price": realized - _closed_cost(later, "realizedPnl"),
        "funding": now["funding"] + sum(float(r.get("payment") or 0.0) for r in _after(funding, moment)),
    }


def _volume(
    history: History, user: str, account: dict, fills: list[dict], funding: list[dict],
    first: int, last: int, fees: float,
) -> float:
    """What the account traded in weeks `first` to `last`, `fees` paid in all.

    Exact from its closed positions. Else a week whose volume was saved counts
    as saved: that was worked out while more of its trades could be read. The
    rest is estimated.
    """
    start, end = week_window(first)[0].timestamp(), _ended(last)
    # Only an account with trades missing has an entry.
    if history.closed_from.get(user, float("inf")) <= start:
        return _closed_volume([row for row in history.closed[user] if start < _closed_at(row) <= end])
    volume = 0.0
    inside = _between(fills, week_window(first)[0].timestamp(), _ended(last))
    for week in range(first, last + 1):
        saved = history.saved.get(week, {}).get(user, {})
        before = _totals_at(history, user, account, fills, funding, week - 1)
        if "volume" not in saved or before is None:
            continue
        volume += saved["volume"]
        fees -= saved["fees"] - before["fees"]
        inside = [row for row in inside if not _ended(week - 1) <= (_when(row) or 0.0) <= _ended(week)]
    return volume + _volume_estimate(inside, fills, user, fees)


def _volume_estimate(inside: list[dict], fills: list[dict], user: str, fees: float) -> float:
    """The week's trades that were read, plus the ones that were not: the rest
    of the week's fees, at the fee rate of every trade read."""
    read, every = _own_fees(inside, user), _own_fees(fills, user)
    if -every.fees_usd <= CENT:
        return read.volume_usd
    unread = max(0.0, fees - -read.fees_usd)
    return read.volume_usd + unread * every.volume_usd / -every.fees_usd


def _missing_note(history: History, users: list[str]) -> str:
    oldest = [history.reads_from[user] for user, _kin, _account, fills, *_ in history.per_account
              if user in users and fills]
    since = f" before {dt.datetime.fromtimestamp(max(oldest), UTC):%b %d %H:%M} UTC" if oldest else ""
    return (
        f"the exchange no longer returns the trades of {', '.join(u[:6] for u in users)}{since} "
        "(it keeps each account's latest few thousand), and their totals were not saved then"
    )


# -- each week's end, saved ----------------------------------------------------

_saving = threading.Lock()


def totals_path(config: Any) -> str | None:
    """Where the accounts' totals at each week's end are kept: beside the state file."""
    state_file = getattr(config, "state_file", None)
    return os.path.join(os.path.dirname(state_file) or ".", "week_totals.json") if state_file else None


def load_totals(path: str | None) -> dict[int, dict[str, dict[str, float]]]:
    if not path:
        return {}
    try:
        with open(path, encoding="utf-8") as handle:
            return {
                int(week): {
                    user: {name: float(row[name]) for name in (*COSTS, *OF_THE_WEEK)
                           if name in COSTS or name in row}
                    for user, row in rows.items()
                }
                for week, rows in json.load(handle).items()
            }
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        log.warning("weekly report: %s unreadable (%s)", path, describe(exc))
        return {}


def keep_totals(
    base_url: str,
    trees: Sequence[Sequence[str]],
    week: int,
    path: str,
    *,
    post: Post | None = None,
    get_json: GetJson = _default_get,
) -> None:
    """Save every account's lifetime totals as they were when `week` ended, and
    what it traded and what its unhedged positions made in that week.

    Worth doing soon after: it needs every trade since then to still be
    returned. An account for which that is no longer so is left out.
    """
    have = load_totals(path).get(week, {})
    wanted = [list(tree) for tree in trees if any(user not in have for user in tree)]
    if not wanted:
        return
    history = read_history(base_url, wanted, _ended(week - 1), post=post, get_json=get_json,
                           saved=load_totals(path))
    found = {}
    # Only with every account read can a hedge be told from its absence.
    unhedged = _unhedged_in(history, week) if len(wanted) == len(trees) else {}
    for user, _kin, account, fills, funding, _activity in history.per_account:
        totals = _totals_at(history, user, account, fills, funding, week)
        if totals is None:
            continue
        found[user] = totals
        before = _totals_at(history, user, account, fills, funding, week - 1)
        if before is not None:
            totals["volume"] = _volume(history, user, account, fills, funding, week, week,
                                       totals["fees"] - before["fees"])
        if user in unhedged:
            totals["unhedged"] = unhedged[user]
    with _saving:
        saved = load_totals(path)
        # What was saved first stands: it was read closest to the week's end.
        saved[week] = {**found, **saved.get(week, {})}
        temp = f"{path}.tmp"
        with open(temp, "w", encoding="utf-8") as handle:
            json.dump(saved, handle)
        os.replace(temp, path)
    log.info("weekly report: saved the totals of %d account(s) at the end of week %d", len(found), week)


def build_report(
    base_url: str,
    trees: Sequence[Sequence[str]],
    week: int,
    *,
    post: Post | None = None,
    get_json: GetJson = _default_get,
    indexer_url: str = INDEXER_URL,
    saved_in: str | None = None,
) -> WeekReport:
    """Read one week's spend and points. `trees`: each master's accounts, master
    first. `saved_in`: the file `keep_totals` writes."""
    start, _end = week_window(week)
    history = read_history(
        base_url, trees, start.timestamp(), post=post, get_json=get_json,
        indexer_url=indexer_url, saved=load_totals(saved_in),
    )
    return week_from(history, week)


@dataclass
class Summary:
    """Every week, and what they cost together, for the average across them.

    The total is worked out over the whole stretch, not added up from the
    weeks: an account's lifetime totals can tell what it all cost even where
    they cannot tell which week it was spent in.
    """

    reports: list[WeekReport]
    whole: WeekReport

    @property
    def active(self) -> list[WeekReport]:
        """The weeks something happened in, or may have: volume traded, AURA
        paid, or trades that can no longer be read."""
        return [r for r in self.reports if r.volume > 0 or r.total_points > 0 or r.missing]

    @property
    def points(self) -> float:
        return sum(report.total_points for report in self.reports)


def build_summary(
    base_url: str,
    trees: Sequence[Sequence[str]],
    weeks: Sequence[int],
    *,
    post: Post | None = None,
    get_json: GetJson = _default_get,
    indexer_url: str = INDEXER_URL,
    saved_in: str | None = None,
) -> Summary:
    """Every week from the first to the last of `weeks`, from one read of the history."""
    first, last = min(weeks), max(weeks)
    history = read_history(
        base_url, trees, week_window(first)[0].timestamp(), post=post, get_json=get_json,
        indexer_url=indexer_url, max_pages=ALL_WEEKS_PAGES, saved=load_totals(saved_in),
    )
    return Summary([week_from(history, week) for week in range(first, last + 1)],
                   _span(history, first, last))


def render_summary(summary: Summary, now: dt.datetime | None = None) -> list[str]:
    """The average cost across every week, then one line per active week.

    `now` falls inside the last week when it is the week in progress (the
    all-time figure): the header then ends at "now", not at a date to come.
    """
    reports, whole = summary.reports, summary.whole
    first, last = reports[0], reports[-1]
    active = summary.active
    spent, volume, points = whole.spent, whole.volume, summary.points
    at_least = "at least " if whole.missing else ""
    until = "now" if now is not None and now < last.end else f"{last.end:%b %d} UTC"
    lines = [
        f"Weeks {first.week}-{last.week}: {first.start:%b %d} -> {until}, "
        f"{len(active)} with trading or AURA",
        f"Spent     {at_least}${spent:,.2f}",
        _costs(whole),
        *_bets(whole),
    ]
    if volume:
        bps = spent / volume * 1e4
        about = at_least or ("~" if whole.volume_estimated else "")
        rate = "" if whole.missing else f"  ({bps:.2f} bps, ${spent / volume * 1e6:,.0f} per $1M)"
        lines.append(f"Volume    {about}${volume:,.0f}{rate}")
    else:
        lines.append("Volume    $0")
    lines.append(f"AURA      {points:,.0f}")
    if points > 0 and spent > 0 and not whole.missing:
        lines.append(f"Cost      ${spent / points:,.4f} per AURA, {points / spent:,.1f} AURA per $1")
    if active:
        lines.append(
            f"Per week  ${spent / len(active):,.2f} spent, ${volume / len(active):,.0f} volume, "
            f"{points / len(active):,.0f} AURA  (average of {len(active)} active)"
        )
        lines.append("")
        lines.append("Week   spent      volume       bps   AURA     $/AURA")
        for report in reversed(active):
            if report.missing:
                lines.append(f"{report.week:>4}  {'?':>8}  {'?':>11}  {'?':>5}  "
                             f"{report.total_points:>6,.0f}  {'?':>8}")
                continue
            bps = f"{report.spent / report.volume * 1e4:5.2f}" if report.volume else "    -"
            per = (f"{report.spent / report.total_points:8.4f}"
                   if report.total_points > 0 and report.spent > 0 else "       -")
            lines.append(
                f"{report.week:>4}  {report.spent:>8,.2f}  {report.volume:>11,.0f}  {bps}  "
                f"{report.total_points:>6,.0f}  {per}"
            )
    if any(report.missing for report in active):
        lines.append("? = the exchange no longer returns all of that week's trades"
                     + ("" if whole.missing else "; the totals above include them"))
    lines += [f"! {caveat}" for caveat in whole.caveats if "positions were open" not in caveat]
    return lines


def week_points(categories: dict, week: int) -> dict[str, float]:
    """This week's AURA by kind, from an indexer wallet's categories.

    Two namings pay one week. The campaign's own: `mainnet_week9_trading`,
    `_maker`, `_boost`. And the Challenger Series' Gauntlet, counted in weeks
    of its own: `challenger_week_3_gauntlet` is mainnet week 9, because its
    week 1 was paid with mainnet week 7.
    """
    found: dict[str, float] = {}
    mainnet = f"mainnet_week{week}_"
    challenger = f"challenger_week_{week - CHALLENGER_OFFSET}_"
    for name, value in categories.items():
        try:
            points = float(value)
        except (TypeError, ValueError):
            continue
        if name.startswith(mainnet):
            kind = name[len(mainnet):]
        elif week > CHALLENGER_OFFSET and name.startswith(challenger):
            kind = name[len(challenger):]
        else:
            continue
        found[kind] = found.get(kind, 0.0) + points
    return found


def _held(account: dict, symbol: str) -> float:
    """This account's position in `symbol` now, signed."""
    for position in account.get("positions") or []:
        if (position.get("symbol") or position.get("sym")) == symbol:
            try:
                return float(position.get("size") or position.get("sz") or 0.0)
            except (TypeError, ValueError):
                return 0.0
    return 0.0


def _money(value: float) -> str:
    """Two decimals, without the "-0.00" a rounding of a tiny negative gives."""
    return f"{round(value, 2) + 0.0:,.2f}"


def _balance(value: float, known: bool) -> str:
    return f"${_money(value)}" if known else "not known"


def _costs(report: WeekReport) -> str:
    price = "not known" if report.missing else f"${_money(report.price)}"
    return f"  fees ${_money(report.fees)} + spread/slippage {price} + funding ${_money(report.funding)}"


def _bets(report: WeekReport) -> list[str]:
    if abs(report.unhedged) < CENT:
        return []
    sign = "+" if report.unhedged > 0 else "-"
    return [f"Unhedged  {sign}${_money(abs(report.unhedged))}  "
            "(price result of positions with no hedge on these accounts, not in Spent)"]


def render(
    report: WeekReport, names: dict[str, str] | None = None, now: dt.datetime | None = None
) -> list[str]:
    """The report as lines of plain text. With `now` inside the week, the week
    in progress: it ends at "now", and its AURA is not paid yet."""
    names = names or {}
    running = now is not None and now < report.end
    until = "UTC -> now" if running else f"-> {report.end:%b %d %H:%M} UTC"
    lines = [
        f"Week {report.week}: {report.start:%b %d %H:%M} {until}",
        f"Balance   {_balance(report.balance_start, report.start_known)} -> "
        f"{_balance(report.balance_end, report.end_known)}  ({report.accounts} accounts)",
    ]
    if abs(report.external_net) >= 0.01:
        lines.append(f"In/out    {'+' if report.external_net >= 0 else '-'}${abs(report.external_net):,.2f}"
                     "  (from/to wallets outside these accounts)")
    if report.missing and not report.volume:
        lines += ["Spent     not known", "Volume    not known"]
    else:
        at_least = "at least " if report.missing else ""
        lines.append(f"Spent     {at_least}${report.spent:,.2f}")
        lines.append(_costs(report))
        lines += _bets(report)
        if report.volume:
            bps = report.spent / report.volume * 1e4
            about = at_least or ("~" if report.volume_estimated else "")
            rate = "" if report.missing else f"  ({bps:.2f} bps, {bps / 100:.4f}%)"
            lines.append(f"Volume    {about}${report.volume:,.0f}{rate}")
        else:
            lines.append("Volume    $0")
    if report.points and not running:  # a week's AURA is paid when it ends
        each = ", ".join(
            f"{names.get(master, master[:6])} {sum(cats.values()):,.0f}"
            for master, cats in report.points.items()
        )
        lines.append(f"AURA      {report.total_points:,.0f}  ({each})")
        kinds: dict[str, float] = {}
        for cats in report.points.values():
            for name, value in cats.items():
                kinds[name] = kinds.get(name, 0.0) + value
        if kinds:
            lines.append("  " + ", ".join(f"{name} {value:,.0f}" for name, value in sorted(kinds.items())))
        if report.total_points > 0 and report.spent > 0 and not report.missing:
            lines.append(f"Cost      ${report.spent / report.total_points:,.4f} per AURA,"
                         f" {report.total_points / report.spent:,.1f} AURA per $1")
    lines += [f"! {caveat}" for caveat in report.caveats]
    return lines
