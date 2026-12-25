"""What the Telegram menu's ⚙️ Settings can change, and how a typed value is read.

Each setting names where it lives in settings.yaml -- top level, a block, or
one market -- how to read what is set now off the loaded config, and what
kind of value it takes. Writing goes through the terminal menu's own writers,
which load the edited file before it replaces the real one: a value the bot
would refuse to start with is refused here, with the reason, and the file is
left as it was.

Left out on purpose: the telegram block (whoever holds the chat must not be
able to hand it to someone else), the key file, the access gate, and the
plumbing -- urls, intervals, the state file.
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

TOP = ""
MARKET = "market"


@dataclass(frozen=True)
class Setting:
    id: str          # short: it rides in Telegram's 64-byte callback data
    block: str       # TOP, a block name, or MARKET
    key: str         # the key as the file spells it
    label: str
    kind: str        # "number", "int" or "span"
    help: str
    read: Callable[[Any], Any]
    # The modes it does anything in; None is every mode.
    modes: tuple[str, ...] | None = None


def _span(span, single):
    return span if span is not None else single


# By what an operator looks for, not by the block of settings.yaml a value
# lives in: the spread and slippage limits are `taking:`, but they are how
# auto-spread trades too, and nobody looks for them under delta-neutral.
# A setting that does nothing in the current mode is not shown (`modes`),
# nor is a section left with none.
SECTIONS: dict[str, tuple[str, list[Setting]]] = {
    "spread": ("💧 Spread & slippage", [
        Setting("spread", "taking", "max_spread_bps", "Max spread bps", "number",
                "wait while the spread is wider than this",
                lambda c: c.taking.max_spread_bps,
                modes=('delta-neutral', 'auto-spread')),
        Setting("slip", "taking", "max_slippage_bps", "Max slippage bps", "number",
                "depth is counted only this far from the best price",
                lambda c: c.taking.max_slippage_bps,
                modes=('delta-neutral', 'auto-spread')),
        Setting("depth", "taking", "depth_fraction", "Share of depth", "number",
                "a slice takes at most this share of the thinner side, e.g. 0.5",
                lambda c: c.taking.depth_fraction,
                modes=('delta-neutral', 'auto-spread')),
        Setting("pace", "taking", "slice_interval_s", "Pause between slices, s", "number",
                "seconds between one hedged slice and the next",
                lambda c: c.taking.slice_interval_s,
                modes=('delta-neutral', 'auto-spread')),
    ]),
    "size": ("📏 Size & leverage", [
        Setting("asize", "auto_spread", "notional_usd", "Size per cycle $", "span",
                "dollars per cycle in a market auto-spread picks that is not in "
                "📈 Per-market sizes; a range is drawn fresh each cycle",
                lambda c: c.auto_spread.notional_usd,
                modes=('auto-spread',)),
        Setting("alev", "auto_spread", "leverage", "Leverage", "number",
                "1-50 for those markets, capped by each market's own maximum",
                lambda c: c.auto_spread.leverage,
                modes=('auto-spread',)),
        Setting("apair", "auto_spread", "markets_per_cycle", "Markets per cycle", "int",
                "1 = one market; 2 = a pair: long one, short another, each sized "
                "against half the margin",
                lambda c: c.auto_spread.markets_per_cycle,
                modes=('auto-spread',)),
        Setting("margin", TOP, "max_margin_fraction", "Margin used, fraction", "number",
                "share of each account's margin the sizes may use, e.g. 0.25",
                lambda c: c.max_margin_fraction),
    ]),
    "pool": ("👥 Groups & stacking", [
        Setting("groups", "pool", "max_groups", "Groups at once", "int",
                "how many pairs trade at the same time",
                lambda c: c.max_groups),
        Setting("ammr", "auto_spread", "max_mmr", "Stack up to MMR", "number",
                "open more groups on the same accounts while margin used / equity "
                "stays within this, e.g. 0.6; 0 = one group at a time",
                lambda c: c.auto_spread.max_mmr,
                modes=('auto-spread',)),
        Setting("level", TOP, "rebalance_usd", "Rebalance at $ apart", "number",
                "after a group finishes, move margin between a master and its subs once "
                "their balances differ by more than this, e.g. 300; 0 = off",
                lambda c: c.rebalance_usd),
        Setting("hedgers", "pool", "max_takers", "Accounts per hedge", "int",
                "how many accounts may share one hedge (delta-neutral always uses 1)",
                lambda c: c.max_takers,
                modes=('multi', 'single')),
    ]),
    "targets": ("🎯 Run targets", [
        Setting("burn", "execution_target", "burn_usd", "Fee budget $", "number",
                "stop once this much has been spent on fees; 0 = no limit",
                lambda c: c.target.burn_usd),
        Setting("volume", "execution_target", "volume_usd", "Volume target $", "number",
                "stop once this much volume is done; 0 = no limit",
                lambda c: c.target.volume_usd),
        Setting("cycles", "execution_target", "cycles", "Cycles", "int",
                "stop after this many open/hold/close cycles; 0 = no limit",
                lambda c: c.target.cycles),
        Setting("hold", TOP, "hold_minutes", "Hold, minutes", "span",
                "how long each cycle holds before closing; a range like 0.5-1.5",
                lambda c: c.hold_minutes),
        Setting("phase", TOP, "max_phase_minutes", "Max open/close, min", "number",
                "an open or close taking longer than this is called stuck",
                lambda c: c.max_phase_minutes),
    ]),
    "risk": ("🛡 Risk & pauses", [
        Setting("exposure", "risk", "max_net_exposure_usd", "Max one-sided $", "number",
                "one-sided exposure allowed before the kill switch; keep it at least "
                "twice the largest order",
                lambda c: c.risk.max_net_exposure_usd),
        Setting("position", "risk", "max_position_usd", "Max position $", "number",
                "per account, per market",
                lambda c: c.risk.max_position_usd),
        Setting("rejects", "risk", "max_reject_streak", "Rejects in a row", "int",
                "rejected orders in a row before the bot stops",
                lambda c: c.risk.max_reject_streak),
        Setting("impact", "risk", "max_hedge_impact_bps", "Max hedge slippage bps", "number",
                "refuse a hedge that would slip more than this; 0 = no limit",
                lambda c: c.risk.max_hedge_impact_bps),
        Setting("move", "pause", "max_move_bps", "Pause on move, bps", "number",
                "pause opening when the price moved this much; 0 = off",
                lambda c: c.pause.max_move_bps),
        Setting("window", "pause", "window_minutes", "Move window, min", "number",
                "the move is measured over this many minutes",
                lambda c: c.pause.window_minutes),
        Setting("calm", "pause", "calm_minutes", "Calm before resuming, min", "number",
                "resume once it has been calm this long",
                lambda c: c.pause.calm_minutes),
    ]),
}


def shows(setting: Setting, mode: str) -> bool:
    """Whether `setting` does anything in `mode`."""
    return setting.modes is None or mode in setting.modes


def visible(mode: str) -> list[tuple[str, str, list[Setting]]]:
    """(key, title, settings) of each section `mode` uses, in order."""
    out = []
    for key, (title, settings) in SECTIONS.items():
        shown_here = [s for s in settings if shows(s, mode)]
        if shown_here:
            out.append((key, title, shown_here))
    return out


MARKET_SETTINGS: list[Setting] = [
    Setting("notional", MARKET, "notional_usd", "Size per cycle $", "span",
            "dollars per cycle; a range like 2000-3500 is drawn fresh each cycle",
            lambda leg: _span(leg.notional_span, leg.notional_usd)),
    Setting("cap", MARKET, "max_order_notional_usd", "Max order $", "span",
            "the largest single order; 0 = the whole size in one order",
            lambda leg: _span(leg.max_order_span, leg.max_order_notional_usd)),
    Setting("lev", MARKET, "leverage", "Leverage", "number",
            "1-50, capped by the market's own maximum",
            lambda leg: leg.leverage),
    Setting("offset", MARKET, "offset_bps", "Maker offset bps", "span",
            "how far from the touch the maker order rests (not used in delta-neutral)",
            lambda leg: _span(leg.offset_span, leg.offset_bps)),
    Setting("dist", MARKET, "max_distance_bps", "Re-price at bps", "number",
            "re-price the resting order once it drifts this far (not delta-neutral)",
            lambda leg: leg.max_distance_bps),
    Setting("patience", MARKET, "chase_patience_s", "Chase after, s", "number",
            "unfilled this long: go and get it; 0 = wait forever (not delta-neutral)",
            lambda leg: leg.chase_patience_s),
    Setting("ticks", MARKET, "improve_ticks", "Improve ticks", "int",
            "post this many ticks better than the best price (not delta-neutral)",
            lambda leg: leg.improve_ticks),
]

BY_ID: dict[str, Setting] = {
    setting.id: setting
    for _, settings in SECTIONS.values()
    for setting in settings
} | {setting.id: setting for setting in MARKET_SETTINGS}


# -- values ---------------------------------------------------------------------

_SUFFIX = {"k": 1e3, "m": 1e6}


# A comma that groups thousands: 1,500 and 100,000.50, but not 0,500.
_THOUSANDS = re.compile(r"[1-9]\d{0,2}(,\d{3})+(\.\d+)?")


def number(text: str) -> float:
    """A number as people type it: 250k, $1,500, 0.5 and 0,5. Never negative.

    A comma was always dropped, so "2,5" for a spread was saved as 25.
    """
    raw = re.sub(r"[$_\s]", "", text.lower())
    scale = 1.0
    if raw and raw[-1] in _SUFFIX:
        scale, raw = _SUFFIX[raw[-1]], raw[:-1]
    if _THOUSANDS.fullmatch(raw):
        raw = raw.replace(",", "")
    elif raw.count(",") == 1 and "." not in raw:
        raw = raw.replace(",", ".")
    try:
        value = float(raw) * scale
    except ValueError:
        raise ValueError(f"{text.strip()!r} is not a number") from None
    if not math.isfinite(value) or value < 0:
        raise ValueError("it must be zero or more")
    return value


def amount(text: str) -> float | None:
    """`text` as dollars, or None when it is not a number."""
    try:
        return number(text)
    except ValueError:
        return None


def render(value: float) -> str:
    """A number as the file spells it: 100, not 100.0; 0.25, not 2.5e-01."""
    if float(value).is_integer():
        return str(int(value))
    return f"{value:.10f}".rstrip("0").rstrip(".")


def parse(setting: Setting, text: str) -> str:
    """What to write for `text`, or ValueError saying what is wrong with it."""
    if setting.kind == "int":
        value = number(text)
        if not value.is_integer():
            raise ValueError("it must be a whole number")
        return str(int(value))
    if setting.kind == "span":
        parts = [part for part in re.split(r"\s*(?:-|–|—|\.\.|to)\s*", text.strip()) if part]
        if len(parts) == 1:
            return render(number(parts[0]))
        if len(parts) == 2:
            low, high = number(parts[0]), number(parts[1])
            if low > high:
                low, high = high, low
            return render(low) if low == high else f"{render(low)}-{render(high)}"
        raise ValueError("send one number, or a range like 100-200")
    return render(number(text))


def shown(value: Any) -> str:
    """The current value, the way the file would spell it."""
    if value is None:
        return "-"
    low, high = getattr(value, "low", None), getattr(value, "high", None)
    if low is not None and high is not None:
        return render(low) if low == high else f"{render(low)}-{render(high)}"
    if isinstance(value, bool):
        return "on" if value else "off"
    if isinstance(value, (int, float)):
        return render(value)
    return str(value)


def example(setting: Setting) -> str:
    if setting.kind == "span":
        return "a number, or a range like 100-200"
    if setting.kind == "int":
        return "a whole number"
    return "a number"


# -- the summary on the Settings screen -------------------------------------


def _value(setting_id: str, config: Any) -> str:
    return shown(BY_ID[setting_id].read(config))


def _limit(setting_id: str, config: Any, unit: str = "$") -> str:
    """A budget or target, with 0 said as what it means."""
    value = BY_ID[setting_id].read(config)
    if not value:
        return "no limit"
    return f"{unit}{shown(value)}"


def summary(config: Any) -> list[str]:
    """The numbers an operator looks for, without opening a section.

    Only what the current mode uses: a spread limit means nothing to a maker
    mode, and a stacking limit nothing outside auto-spread.
    """
    mode = config.mode
    lines = []
    if mode in ("delta-neutral", "auto-spread"):
        depth = BY_ID["depth"].read(config)
        lines.append(
            f"Spread ≤ {_value('spread', config)} bps · Slippage ≤ {_value('slip', config)} bps"
            f" · Depth {render(depth * 100)}%"
        )
    groups = f"Groups {_value('groups', config)}"
    if mode == "auto-spread":
        pairs = "pairs" if BY_ID["apair"].read(config) >= 2 else "one market a cycle"
        mmr = BY_ID["ammr"].read(config)
        stack = f"stack to MMR {shown(mmr)}" if mmr else "no stacking"
        lines.append(
            f"Size ${_value('asize', config)} at {_value('alev', config)}x · {pairs}"
            f" · {stack} · {groups}"
        )
    else:
        lines.append(f"{groups} · Margin used {_value('margin', config)}")
    apart = BY_ID["level"].read(config)
    if apart:
        lines.append(f"Rebalance when accounts are ${shown(apart)} apart")
    lines.append(
        f"Fee budget {_limit('burn', config)} · Volume {_limit('volume', config)}"
        f" · Hold {_value('hold', config)} min"
    )
    move = BY_ID["move"].read(config)
    pause = f"pause on a {shown(move)} bps move" if move else "no pause on moves"
    lines.append(
        f"Max one-sided ${_value('exposure', config)} · Max position ${_value('position', config)}"
        f" · {pause}"
    )
    return lines
