"""Turning configured sizes into sizes the accounts can actually carry.

Two steps, in order.

**Dollars into coins.** A leg written as `notional_usd: 100` has no size until
there is a price, so `resolve_notionals` converts it at startup and writes the
result into `leg.size`. Everything downstream reads `size` and never learns
which way the leg was written.

This is why dollars are the better unit. A size in the base coin is a trap the
moment a symbol changes: swapping `SOL-USD` for `ETH-USD` and leaving
`size: 2.0` asks for 2 ETH, and at $2,600 that is a $5,200 position where the
old one was $200. The exchange answers with a rejection that says nothing about
the cause. `notional_usd: 200` means the same thing in either market.

**Coins into what fits.** The configured size is then treated as a ceiling
rather than an instruction. When every account can carry it within
`MARGIN_HEADROOM` of its available margin, it is used exactly as written. When
one cannot, every leg is scaled by the same factor until the whole cycle fits
inside `max_margin_fraction` of the smallest account's available margin.

**Every account is checked, and the smallest one decides.** Any account in the
pool can be drawn as a group's maker, which carries one side of the whole
cycle, so a cycle sized for a richer account would strand the poorer one
mid-entry with a position it cannot hedge.

**Scaling is proportional.** Halving one leg and leaving the other would change
the balance between them, which is a decision the operator made in the config,
not one to be made here by arithmetic.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from .marketdata import MarketSpec, min_order_size, round_size

log = logging.getLogger(__name__)


class SizingError(Exception):
    """The cycle cannot be sized as configured."""


class InsufficientMargin(SizingError):
    """Even the scaled-down size cannot be traded."""


class Unpriceable(SizingError):
    """A dollar size cannot be turned into a quantity without a price."""


@dataclass(frozen=True)
class LegSizing:
    symbol: str
    configured: float
    actual: float
    notional_usd: float
    margin_usd: float

    @property
    def scaled(self) -> bool:
        return self.actual < self.configured


@dataclass(frozen=True)
class SizingPlan:
    legs: list[LegSizing]
    budget_usd: float
    required_usd: float
    scale: float

    @property
    def scaled(self) -> bool:
        return self.scale < 1.0

    def describe(self) -> str:
        parts = [
            f"{leg.symbol} {leg.actual:g}"
            + (f" (from {leg.configured:g})" if leg.scaled else "")
            for leg in self.legs
        ]
        return (
            f"{', '.join(parts)} -- margin ${self.required_usd:,.2f} "
            f"of ${self.budget_usd:,.2f} available to this cycle"
        )


# Below this the legs count as comparable, and blaming their ratio for a
# failure would send the operator to fix something that is not wrong.
_LOPSIDED_RATIO = 3.0


def _why_it_did_not_fit(
    leg, legs, prices: dict[str, float], budget: float, spec, scale: float
) -> str:
    """Explain the actual cause, which is one of three quite different things."""
    def notional(other) -> float:
        return (prices.get(other.symbol) or 0.0) * other.size

    biggest = max(legs, key=notional)
    mine = notional(leg)

    if scale >= 1.0:
        # Nothing was scaled: the accounts could afford exactly what was asked
        # for, and what was asked for is below the market's own floor. Money is
        # not the problem, and saying it is sends the operator to deposit funds
        # that will change nothing.
        return (
            f" Nothing was scaled down -- the accounts can afford this cycle. "
            f"The configured size is simply under the market's floor: raise this "
            f"leg to at least ${spec.min_notional:g}, or trade a market with a "
            f"lower minimum."
        )

    if mine > 0 and notional(biggest) / mine >= _LOPSIDED_RATIO:
        # Scaling is proportional, so a lopsided pair starves the smaller leg
        # first. Evening the sizes up fixes it; adding funds mostly does not.
        return (
            f" The legs are {notional(biggest) / mine:.0f}x apart in dollar terms -- "
            f"{biggest.symbol} is ${notional(biggest):,.0f} against ${mine:,.0f} -- "
            f"and scaling keeps that ratio, so the smaller leg hits its floor first. "
            f"Even the two sizes up."
        )

    # Comparable legs: the budget itself is simply too small to clear this
    # market's minimum, whatever the split.
    return (
        f" The legs are already comparable, so this is the budget: ${budget:,.2f} "
        f"split across {len(legs)} legs cannot clear {leg.symbol}'s "
        f"${spec.min_notional:g} minimum. Fund the accounts, raise leverage, or "
        f"trade a market with a lower minimum."
    )


def draw_sizes(legs: list) -> None:
    """Redraw every leg written as a range. In place, before sizes are resolved.

    Called once per cycle. A leg written as a plain number is untouched, so
    this is a no-op for a config that asks for no variation.

    Sizes drift within their range rather than repeating exactly, because an
    exact repeat is a shape in the fill history: the same notional, cycle after
    cycle, from the same pair of accounts, is the one thing a series of trades
    cannot help but advertise about itself.
    """
    for leg in legs:
        if leg.notional_span is not None and leg.notional_span.is_range:
            leg.notional_usd = leg.notional_span.pick()
        if leg.max_order_span is not None and leg.max_order_span.is_range:
            leg.max_order_notional_usd = leg.max_order_span.pick()


def resolve_notionals(
    *,
    legs: list,
    specs: dict[str, MarketSpec],
    prices: dict[str, float],
) -> None:
    """Convert every dollar-denominated leg into a base-coin size, in place.

    Legs already written in the base coin are left untouched, so a config
    mixing the two units works and an old config behaves exactly as before.

    In place, because everything downstream -- the chaser's targets, the hedge
    ceilings, the exit sizes -- reads `leg.size` from the config, and a second
    source of truth for size is how the two end up disagreeing.
    """
    for leg in legs:
        if not leg.priced_in_usd:
            continue

        price = prices.get(leg.symbol) or 0.0
        if price <= 0:
            raise Unpriceable(
                f"{leg.symbol}: no price available, so a dollar size cannot be "
                f"converted into a quantity. Check the market is listed and "
                f"the symbol is spelled as the exchange spells it."
            )

        spec = specs[leg.symbol]

        if leg.notional_usd > 0:
            leg.size = round_size(leg.notional_usd / price, spec)
            if leg.size < spec.lot_size:
                raise InsufficientMargin(
                    f"{leg.symbol}: ${leg.notional_usd:,.2f} is under one lot "
                    f"({spec.lot_size:g} = ${spec.lot_size * price:,.2f} at "
                    f"${price:,.2f}). Raise notional_usd for this leg."
                )
            log.info(
                "%s: $%s -> %g at $%s",
                leg.symbol, f"{leg.notional_usd:,.2f}", leg.size, f"{price:,.2f}",
            )

        if leg.max_order_notional_usd > 0:
            # A cap rounded down to nothing would stop every order, so it
            # floors at the smallest order the market actually accepts --
            # which is the larger of its lot and its minimum notional.
            #
            # The notional is the one that bites. ETH-USD takes a lot of
            # 0.0001, around forty cents, but refuses any order under $50: a
            # $25 cap passed the lot test, sized every resting order at $25,
            # and had all of them rejected. Five in a row is the kill switch.
            floor = min_order_size(spec, price)
            asked = round_size(leg.max_order_notional_usd / price, spec)
            leg.max_order_size = max(asked, floor)
            if asked < floor:
                log.warning(
                    "%s: max_order_notional_usd of $%s is under the market's $%s "
                    "minimum, so orders will be $%s -- the smallest it accepts",
                    leg.symbol,
                    f"{leg.max_order_notional_usd:,.2f}",
                    f"{spec.min_notional:g}",
                    f"{floor * price:,.2f}",
                )

    # Outside the loop above, because a leg written in the base coin skips it
    # entirely and still needs a cap.
    for leg in legs:
        if leg.max_order_size <= 0:
            # No cap configured means the whole leg goes in one order, which is
            # what `config.LegConfig.validate` documents. It was not what
            # happened: the chaser takes `min(remaining, max_order_size)`, so a
            # zero cap sized every order at zero and the leg never placed
            # anything -- silently, because nothing about it is an error.
            leg.max_order_size = leg.size


# The most of an account's available margin one cycle may take. The rest is
# what stands between an individually directional account and liquidation
# while its hedge is in flight, and what pays the cycle's fees.
MARGIN_HEADROOM = 0.8


# How far above the market's minimum order a position is opened. Under the
# minimum it can no longer be closed, and the minimum is in dollars: a position
# opened at exactly $50 was stuck after the first tick down.
CLOSE_ROOM = 1.2


def plan_sizes(
    *,
    legs: list,
    specs: dict[str, MarketSpec],
    prices: dict[str, float],
    available_margin: dict[str, float],
    max_margin_fraction: float = 0.25,
) -> SizingPlan:
    """Decide what each leg may actually open.

    `available_margin` is keyed by account; the smallest value binds. Returns
    the configured sizes unchanged when they already fit.

    There is a step between the two rules, and it is the documented one: a
    cycle needing 79% of margin is used as written, one needing 81% is cut to
    `max_margin_fraction` -- a quarter by default, so to about a third of what
    was asked. Smoothing it to just under the headroom would put the case
    this was built for, a size written for another market, on most of the
    margin; the fraction is the operator's to raise.

    Raises `InsufficientMargin` when a scaled leg would fall below the
    exchange's minimum order size, since trading it is not possible and a
    rejection at the first order is a worse way to find out.
    """
    if not available_margin:
        raise InsufficientMargin("no account margin could be read")

    smallest = min(available_margin.values())
    if smallest <= 0:
        raise InsufficientMargin(
            "no margin available -- deposit, or move some to the sub-account "
            "from Accounts Management -> Balance Subaccounts"
        )

    def margin_for(leg, size: float) -> float:
        price = prices.get(leg.symbol) or 0.0
        leverage = leg.leverage or 1.0
        return size * price / leverage

    required = sum(margin_for(leg, leg.size) for leg in legs)
    if required <= 0:
        raise InsufficientMargin("could not price the legs -- no market data")

    # The configured size is used as written whenever both accounts can carry
    # it with headroom to spare. The fraction is a fallback, not a permanent
    # cap: an operator who sized a cycle deliberately should get that cycle --
    # but not one that takes every dollar of margin. Each account is
    # individually directional, so an account at 100% has nothing between one
    # adverse move while its hedge is in flight and its liquidation.
    if required <= smallest * MARGIN_HEADROOM:
        scale = 1.0
        budget = smallest
    else:
        # Capped by the headroom too, and never above the configured size: a
        # fraction of 1.0 used to give a budget over the requirement, and the
        # "scaled" cycle came out LARGER than written, on all of the margin.
        budget = smallest * min(max_margin_fraction, MARGIN_HEADROOM)
        scale = min(1.0, budget / required)
        # It used to say "80% of it may be used" and then scale to a quarter,
        # which read as a miscalculation.
        log.warning(
            "configured sizes need $%.2f of margin, more than %.0f%% of the $%.2f "
            "available -- falling back to max_margin_fraction (%.0f%%): scaling "
            "every leg to %.1f%% so the cycle fits inside $%.2f",
            required, MARGIN_HEADROOM * 100, smallest,
            min(max_margin_fraction, MARGIN_HEADROOM) * 100, scale * 100, budget,
        )

    planned: list[LegSizing] = []
    for leg in legs:
        spec = specs[leg.symbol]
        price = prices.get(leg.symbol) or 0.0
        size = round_size(leg.size * scale, spec)

        if size < spec.lot_size:
            raise InsufficientMargin(
                f"{leg.symbol}: ${budget:,.2f} of margin cannot open even one "
                f"lot ({spec.lot_size:g}). Reduce the other leg, raise leverage, "
                f"or fund the accounts."
            )
        notional = size * price
        roomy = min_order_size(spec, price) * CLOSE_ROOM
        if notional >= spec.min_notional and size < roomy:
            # At the bare minimum a small fall in the price makes the position
            # one no order can close. Opened a little larger where the margin
            # carries it.
            roomy = round_size(roomy + spec.lot_size, spec)
            others = sum(margin_for(o, o.size * scale) for o in legs if o is not leg)
            if others + margin_for(leg, roomy) <= smallest * MARGIN_HEADROOM:
                log.info("%s: opening $%.2f rather than $%.2f, so that it can still be "
                         "closed if the price falls", leg.symbol, roomy * price, notional)
                size, notional = roomy, roomy * price
        if notional < spec.min_notional:
            raise InsufficientMargin(
                f"{leg.symbol}: the affordable size {size:g} is ${notional:,.2f}, "
                f"under the ${spec.min_notional:g} minimum the market accepts."
                + _why_it_did_not_fit(leg, legs, prices, budget, spec, scale)
            )
        planned.append(
            LegSizing(
                symbol=leg.symbol,
                configured=leg.size,
                actual=size,
                notional_usd=notional,
                margin_usd=margin_for(leg, size),
            )
        )

    return SizingPlan(
        legs=planned,
        budget_usd=budget,
        required_usd=sum(leg.margin_usd for leg in planned),
        scale=scale,
    )
