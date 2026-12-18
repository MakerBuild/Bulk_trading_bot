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
"""

from __future__ import annotations

import datetime as dt
import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

import requests

from . import wire
from .fees import Realised
from .marketdata import epoch_seconds
from .referral import INDEXER_URL
from .retry import describe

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
    volume: float = 0.0
    # master pubkey -> {category: points} for this week.
    points: dict[str, dict[str, float]] = field(default_factory=dict)
    caveats: list[str] = field(default_factory=list)

    @property
    def spent(self) -> float:
        return self.balance_start + self.external_net - self.balance_end

    @property
    def total_points(self) -> float:
        return sum(sum(cats.values()) for cats in self.points.values())


def _default_post(base_url: str) -> Post:
    def post(body: dict) -> Any:
        response = requests.post(f"{base_url}/account", json=body, timeout=30)
        response.raise_for_status()
        return response.json()

    return post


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
    rows, complete, _reached = _read_rows(post, kind, user, since, max_pages)
    return rows, complete


def _read_rows(
    post: Post, kind: str, user: str, since: float, max_pages: int
) -> tuple[list[dict], bool, bool]:
    """(rows from `since` on, complete, reached).

    `complete`: the read ended on its own, not at `max_pages`. `reached`: a row
    older than `since` came back, so nothing between `since` and the oldest row
    can be missing. A read that is complete but did not reach `since` either
    has nothing older, or the exchange stopped there: it keeps only each
    account's latest few thousand trades and says no more pages when it runs
    out of them -- which one, only the account's own lifetime totals tell.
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
            return _since(rows, since), True, True
        if not cursor or not page:
            return _since(rows, since), True, False
    return _since(rows, since), False, False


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
class History:
    """Every account's history from one moment on, read once.

    One read serves any number of weeks: a week's figures are worked out of
    it, so the summary across every week reads each account's history once
    rather than once per week.
    """

    since: float
    trees: list[list[str]]
    # (user, its tree's accounts, the account now, fills, funding, activity)
    per_account: list[tuple] = field(default_factory=list)
    prices: dict[str, float] = field(default_factory=dict)
    # master pubkey -> the indexer's categories for it, or None if unread.
    categories: dict[str, dict | None] = field(default_factory=dict)
    caveats: list[str] = field(default_factory=list)
    # Accounts whose trades came back only from some point after `since`
    # (see `_read_rows`), and when each account was opened, if its whole
    # transfer history was read.
    cut_short: set[str] = field(default_factory=set)
    opened: dict[str, float | None] = field(default_factory=dict)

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
) -> History:
    """Every account's trades, funding and transfers from `since`, prices, AURA."""
    post = post or _default_post(base_url)
    history = History(since=since, trees=[list(tree) for tree in trees])
    symbols: set[str] = set()
    for tree in trees:
        kin = set(tree)
        for user in tree:
            account = wire.unwrap_full_account(post({"type": "fullAccount", "user": user}))
            fills, full_fills, reached = _read_rows(post, "fills", user, since, max_pages)
            funding, full_funding = rows_since(post, "fundingHistory", user, since, max_pages)
            # From the very first, which is short (transfers only): the oldest
            # row says when the account was opened.
            activity, full_activity = rows_since(post, "activityHistory", user, 0.0, max_pages)
            history.opened[user] = _opened(activity) if full_activity else None
            if full_fills and not reached:
                history.cut_short.add(user)
            if not (full_fills and full_funding and full_activity):
                history.caveats.append(
                    f"{user[:6]}: history longer than this report reads -- figures are a lower bound"
                )
            for row in fills:
                symbol = row.get("symbol") or row.get("sym")
                if symbol:
                    symbols.add(symbol)
            history.per_account.append((user, kin, account, fills, funding, activity))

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


def week_from(history: History, week: int) -> WeekReport:
    """One week's spend and points, worked out of `history`."""
    start, end = week_window(week)
    t0, t1 = start.timestamp(), end.timestamp()
    report = WeekReport(week=week, start=start, end=end)
    everyone = history.everyone
    report.accounts = len(everyone)
    report.caveats = list(history.caveats)
    prices = history.prices

    # An account opened inside the week whose trades the exchange cut short:
    # its own lifetime totals, less what came after the week, are the week's.
    whole = {user for user, _kin, account, fills, _funding, _activity in history.per_account
             if _opened_inside(history, user, account, fills, t0, t1)}

    seen: set = set()
    for user, kin, account, fills, funding, activity in history.per_account:
        if user in whole:
            life = _lifetime(account)
            later = _own_fees(_after(fills, t1), user)
            report.fees += life["fees"] + later.fees_usd
            report.funding += life["funding"] + sum(
                float(r.get("payment") or 0.0) for r in _after(funding, t1))
            report.volume += _volume_estimate(fills, user, life["fees"]) - later.volume_usd
            report.caveats.append(
                f"{user[:6]}: the exchange returned its trades only from "
                f"{dt.datetime.fromtimestamp(_oldest(fills), UTC):%b %d %H:%M} UTC; fees and "
                "spread are the account's own totals, as it was opened this week, and the "
                "volume before then is worked out from the fee rate"
            )
        else:
            _note_if_cut_short(report, history, user, account, fills, t0)
        for row in _between(activity, t0, t1):
            other = row.get("from") if row.get("to") == user else row.get("to")
            if other not in everyone:
                report.external_net += _transfers([row], user)
        if user in whole:
            continue
        inside = _between(fills, t0, t1)
        week_fills = Realised.from_fills(inside, kin, seen, user=user)
        report.fees += -week_fills.fees_usd
        report.volume += week_fills.volume_usd
        report.funding += -sum(float(r.get("payment") or 0.0) for r in _between(funding, t0, t1))

    open_at: dict[str, float] = {}
    for user, kin, account, fills, funding, activity in history.per_account:
        now = _equity(account)
        for label, moment in (("start", t0), ("end", t1)):
            if user in whole and label == "start":
                continue  # opened inside the week: nothing at its start
            later = Realised.from_fills(_after(fills, moment), kin, user=user)
            moved = (
                later.fees_usd
                + later.price_result_usd(prices)
                + sum(float(r.get("payment") or 0.0) for r in _after(funding, moment))
                + _transfers(_after(activity, moment), user)
            )
            if label == "start":
                report.balance_start += now - moved
            else:
                report.balance_end += now - moved
            for symbol, base in later.base_by_symbol.items():
                held = _held(account, symbol) - base
                if abs(held) * prices.get(symbol, 0.0) >= 1.0:
                    open_at[label] = open_at.get(label, 0.0) + held * prices.get(symbol, 0.0)

    # Inside the week, the price result alone: cash in minus cash out on the
    # trades, plus what they left open, valued now. A cost is positive here.
    week_price = Realised()
    for user, kin, account, fills, _funding, _activity in history.per_account:
        if user in whole:
            later = _own_fees(_after(fills, t1), user)
            report.price += _lifetime(account)["price"] + later.price_result_usd(prices)
        else:
            week_price = week_price + Realised.from_fills(_between(fills, t0, t1), kin, user=user)
    report.price += -week_price.price_result_usd(prices)

    for label, net in open_at.items():
        moment = "start" if label == "start" else "end"
        report.caveats.append(
            f"positions were open at the week's {moment} (net ${net:,.2f}); valued at today's price"
        )

    for master, categories in history.categories.items():
        if categories is not None:
            report.points[master] = week_points(categories, week)
    return report


def _own_fees(fills: list[dict], user: str) -> Realised:
    return Realised.from_fills(fills, {user}, user=user)


def _oldest(fills: list[dict]) -> float:
    return min(t for t in (_when(row) for row in fills) if t is not None)


def _opened_inside(
    history: History, user: str, account: dict, fills: list[dict], t0: float, t1: float
) -> bool:
    """The account was opened inside [t0, t1] and its trades did not all come
    back, but every one after t1 did. Its lifetime totals less those later
    trades are then exactly the week's, where the trades read would fall short."""
    opened = history.opened.get(user)
    if user not in history.cut_short or opened is None or not fills:
        return False
    if opened < t0 or _oldest(fills) > t1:
        return False
    return _lifetime(account)["fees"] - -_own_fees(fills, user).fees_usd > CENT


def _volume_estimate(fills: list[dict], user: str, lifetime_fees: float) -> float:
    """The trades read, plus the ones the exchange no longer returns: their
    fees, at the fee rate of the trades read."""
    read = _own_fees(fills, user)
    paid = -read.fees_usd
    if paid <= CENT or read.volume_usd <= 0:
        return read.volume_usd
    return read.volume_usd * max(lifetime_fees, paid) / paid


def _note_if_cut_short(
    report: WeekReport, history: History, user: str, account: dict, fills: list[dict], t0: float
) -> None:
    """Say so when trades inside the week may be missing from what came back."""
    if user not in history.cut_short or not fills:
        return
    if _lifetime(account)["fees"] - -_own_fees(fills, user).fees_usd <= CENT:
        return  # every fee the account ever paid is in the trades read
    oldest = _oldest(fills)
    if oldest <= t0:
        return
    report.caveats.append(
        f"{user[:6]}: the exchange returned its trades only from "
        f"{dt.datetime.fromtimestamp(oldest, UTC):%b %d %H:%M} UTC (it keeps each account's "
        "latest few thousand) -- figures are a lower bound"
    )


def build_report(
    base_url: str,
    trees: Sequence[Sequence[str]],
    week: int,
    *,
    post: Post | None = None,
    get_json: GetJson = _default_get,
    indexer_url: str = INDEXER_URL,
) -> WeekReport:
    """Read one week's spend and points. `trees`: each master's accounts, master first."""
    start, _end = week_window(week)
    history = read_history(
        base_url, trees, start.timestamp(),
        post=post, get_json=get_json, indexer_url=indexer_url,
    )
    return week_from(history, week)


def build_reports(
    base_url: str,
    trees: Sequence[Sequence[str]],
    weeks: Sequence[int],
    *,
    post: Post | None = None,
    get_json: GetJson = _default_get,
    indexer_url: str = INDEXER_URL,
) -> list[WeekReport]:
    """Every week of `weeks`, from one read of the history since the first."""
    start, _end = week_window(min(weeks))
    history = read_history(
        base_url, trees, start.timestamp(),
        post=post, get_json=get_json, indexer_url=indexer_url, max_pages=ALL_WEEKS_PAGES,
    )
    return [week_from(history, week) for week in sorted(weeks)]


@dataclass
class Summary:
    """Every week's figures added up, for the average cost across them."""

    reports: list[WeekReport]

    @property
    def active(self) -> list[WeekReport]:
        """The weeks something happened in: volume traded or AURA paid."""
        return [r for r in self.reports if r.volume > 0 or r.total_points > 0]

    def total(self, name: str) -> float:
        return sum(getattr(report, name) for report in self.reports)

    @property
    def spent(self) -> float:
        return sum(report.spent for report in self.reports)

    @property
    def points(self) -> float:
        return sum(report.total_points for report in self.reports)


def render_summary(summary: Summary, now: dt.datetime | None = None) -> list[str]:
    """The average cost across every week, then one line per active week.

    `now` falls inside the last week when it is the week in progress (the
    all-time figure): the header then ends at "now", not at a date to come.
    """
    reports = summary.reports
    if not reports:
        return ["No finished week yet."]
    first, last = reports[0], reports[-1]
    active = summary.active
    spent, volume, points = summary.spent, summary.total("volume"), summary.points
    until = "now" if now is not None and now < last.end else f"{last.end:%b %d} UTC"
    lines = [
        f"Weeks {first.week}-{last.week}: {first.start:%b %d} -> {until}, "
        f"{len(active)} with trading or AURA",
        f"Spent     ${spent:,.2f}",
        f"  fees ${_money(summary.total('fees'))} + spread/slippage "
        f"${_money(summary.total('price'))} + funding ${_money(summary.total('funding'))}",
    ]
    if volume:
        bps = spent / volume * 1e4
        lines.append(f"Volume    ${volume:,.0f}  ({bps:.2f} bps, ${spent / volume * 1e6:,.0f} per $1M)")
    else:
        lines.append("Volume    $0")
    lines.append(f"AURA      {points:,.0f}")
    if points > 0 and spent > 0:
        lines.append(f"Cost      ${spent / points:,.4f} per AURA, {points / spent:,.1f} AURA per $1")
    if active:
        lines.append(
            f"Per week  ${spent / len(active):,.2f} spent, ${volume / len(active):,.0f} volume, "
            f"{points / len(active):,.0f} AURA  (average of {len(active)} active)"
        )
        lines.append("")
        lines.append("Week   spent      volume       bps   AURA     $/AURA")
        for report in reversed(active):
            bps = f"{report.spent / report.volume * 1e4:5.2f}" if report.volume else "    -"
            per = (f"{report.spent / report.total_points:8.4f}"
                   if report.total_points > 0 and report.spent > 0 else "       -")
            lines.append(
                f"{report.week:>4}  {report.spent:>8,.2f}  {report.volume:>11,.0f}  {bps}  "
                f"{report.total_points:>6,.0f}  {per}"
            )
    caveats = list(dict.fromkeys(c for r in reports for c in r.caveats if "positions were open" not in c))
    lines += [f"! {caveat}" for caveat in caveats]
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
        f"Balance   ${report.balance_start:,.2f} -> ${report.balance_end:,.2f}  ({report.accounts} accounts)",
    ]
    if abs(report.external_net) >= 0.01:
        lines.append(f"In/out    {'+' if report.external_net >= 0 else '-'}${abs(report.external_net):,.2f}"
                     "  (from/to wallets outside these accounts)")
    lines.append(f"Spent     ${report.spent:,.2f}")
    lines.append(f"  fees ${_money(report.fees)} + spread/slippage ${_money(report.price)}"
                 f" + funding ${_money(report.funding)}")
    if report.volume:
        bps = report.spent / report.volume * 1e4
        lines.append(f"Volume    ${report.volume:,.0f}  ({bps:.2f} bps, {bps / 100:.4f}%)")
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
        if report.total_points > 0 and report.spent > 0:
            lines.append(f"Cost      ${report.spent / report.total_points:,.4f} per AURA,"
                         f" {report.total_points / report.spent:,.1f} AURA per $1")
    lines += [f"! {caveat}" for caveat in report.caveats]
    return lines
