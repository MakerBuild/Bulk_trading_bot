"""Auto-spread pairs: one group, two markets, opposite sides on each account.

The opener goes long one market and short another; its sub hedges each leg
as any leg is hedged. Each account then holds two opposite positions, which
offset a move of the whole market. Books and accounts are made up here.
"""

import asyncio
import random
import types

import pytest

from bulkdn import menu

from bulkdn import cli
from bulkdn.config import Config, ConfigError, LegConfig, RiskConfig, load_config
from bulkdn.pairing import Group, Pairing
from bulkdn.state import Phase, StateStore, StrategyState
from strategy_double import bare_strategy

from test_auto_spread import Dispatcher
from test_telegram_settings import Live, all_labels, settings_file  # noqa: F401 - fixture

NVDA, TSLA, MU = "NVDA-USD", "TSLA-USD", "MU-USD"


# -- the setting --------------------------------------------------------------------


def write(tmp_path, text):
    path = tmp_path / "settings.yaml"
    path.write_text("markets:\n  - symbol: BTC-USD\n    notional_usd: 100\n" + text, encoding="utf-8")
    return str(path)


def test_two_markets_per_cycle_is_read(tmp_path):
    config = load_config(write(tmp_path, "auto_spread:\n  markets_per_cycle: 2\n"),
                         require_credentials=False)
    assert config.auto_spread.markets_per_cycle == 2


def test_one_is_the_default(tmp_path):
    assert load_config(write(tmp_path, ""), require_credentials=False).auto_spread.markets_per_cycle == 1


@pytest.mark.parametrize("value, says", [("3", "must be 1"), ("1.5", "whole number")])
def test_anything_but_one_or_two_is_refused(tmp_path, value, says):
    with pytest.raises(ConfigError, match=says):
        load_config(write(tmp_path, f"auto_spread:\n  markets_per_cycle: {value}\n"),
                    require_credentials=False)


async def test_telegram_shows_it_in_the_auto_spread_section(settings_file):  # noqa: F811
    h = Live(settings_file)
    h.c.write_setting = menu.write_setting
    await h.c.press("setauto:tradfi")
    section = await h.c.press("cfg:size")
    assert "Markets per cycle: 1" in all_labels(section)


# -- choosing the two markets -----------------------------------------------------------


class Pairs(Dispatcher):
    def __init__(self, books, **kwargs):
        super().__init__(books, **kwargs)
        self.config.auto_spread.markets_per_cycle = 2


def test_a_pair_is_the_two_markets_the_rule_ranks_first():
    run = Pairs({NVDA: (200.0, 200.01, 10), TSLA: (400.0, 400.04, 10), MU: (300.0, 300.06, 10)})
    assert run._next_pair() == (NVDA, TSLA)
    status = run._auto_status()
    assert "NVDA-USD" in status and "+ TSLA-USD" in status


def test_with_one_market_within_the_limits_no_pair_opens():
    run = Pairs({NVDA: (200.0, 200.01, 10), TSLA: (400.0, 400.4, 10)})
    assert run._next_pair() is None
    assert "a pair needs two" in run._auto_status()


def test_a_single_market_run_is_left_as_it_was():
    run = Dispatcher({NVDA: (200.0, 200.01, 10), TSLA: (400.0, 400.04, 10)})
    assert not run._pairs
    assert run._next_market() == NVDA
    assert "+" not in run._auto_status()


# -- drawing and running a pair ------------------------------------------------------------


def pair_strategy(tmp_path, *, legs_end=Phase.COMPLETE):
    obj = bare_strategy()
    obj._groups = {}
    obj._group_ids = {}
    obj._stop = asyncio.Event()
    obj.state = StrategyState()
    obj.store = StateStore(str(tmp_path / "state.json"))
    obj.symbols = [NVDA, TSLA]
    obj.config = Config(
        markets=[LegConfig(symbol=s, size=1.0) for s in (NVDA, TSLA)],
        risk=RiskConfig(), private_key="x", mode="auto-spread",
    )
    obj.config.auto_spread.markets_per_cycle = 2
    obj.pairing = Pairing(
        pool=["master", "sub"], max_groups=1, rng=random.Random(3),
        owner={"master": 1, "sub": 1}, own_tree=True, tree_roots=frozenset({"master"}),
    )
    obj.ran = []

    async def run_leg(key, size, once=False):
        obj.ran.append((key, size, once, set(obj._groups)))
        obj.state.leg(key).phase = legs_end

    obj._run_leg = run_leg
    obj._next_pair = lambda: (NVDA, TSLA)
    return obj


async def test_a_pair_is_one_group_on_two_markets_in_opposite_directions(tmp_path):
    obj = pair_strategy(tmp_path)
    running = set()
    assert obj._draw_pair(running, {NVDA: 1.5, TSLA: 2.5})
    legs = {}
    drop = obj._drop_finished_leg
    obj._drop_finished_leg = lambda key: (legs.update({key: obj.state.legs[key]}), drop(key))
    await asyncio.gather(*running)

    first, second = (legs[k] for k in ("g1:NVDA-USD", "g1:TSLA-USD"))
    assert not obj.state.legs and obj.state.last_group_id == 1
    assert first.maker == second.maker and first.takers == second.takers, "one pair of accounts"
    assert first.maker_is_buy != second.maker_is_buy, "long one, short the other"
    assert {(key, size, once) for key, size, once, _ in obj.ran} == {
        ("g1:NVDA-USD", 1.5, True), ("g1:TSLA-USD", 2.5, True),
    }
    assert all(seen == {"g1:NVDA-USD", "g1:TSLA-USD"} for *_, seen in obj.ran), \
        "both legs are registered before either runs"
    assert not obj._groups and not obj.pairing.active, "both done: the accounts are back"


async def test_a_pair_still_holding_keeps_its_accounts(tmp_path):
    obj = pair_strategy(tmp_path, legs_end=Phase.HOLD)
    running = set()
    obj._draw_pair(running, {NVDA: 1.0, TSLA: 1.0})
    await asyncio.gather(*running)
    assert set(obj._groups) == {"g1:NVDA-USD", "g1:TSLA-USD"}
    assert obj.pairing.active, "a leg is still open"
    assert not obj._draw_pair(set(), {NVDA: 1.0, TSLA: 1.0}), "no second group on the same accounts"


async def test_after_a_restart_the_two_legs_resume_as_one_pair(tmp_path):
    obj = pair_strategy(tmp_path)
    pairs = []

    async def run_pair(group_id, legs, sizes):
        pairs.append((group_id, sorted(legs), sizes))

    async def run_group(*args):
        pytest.fail("a leg of a pair resumed on its own")

    obj._run_pair, obj._run_group = run_pair, run_group
    obj._restored = [
        (4, Group(NVDA, "master", ("sub",), (1.0,), True), "g4:NVDA-USD"),
        (4, Group(TSLA, "master", ("sub",), (1.0,), False), "g4:TSLA-USD"),
    ]
    obj.state.leg("g4:NVDA-USD", NVDA).target_size = 3.0
    obj.state.leg("g4:TSLA-USD", TSLA).target_size = 2.0
    obj._stop.set()
    await obj._dispatch_groups({NVDA: 1.0, TSLA: 1.0})
    assert pairs == [(4, ["g4:NVDA-USD", "g4:TSLA-USD"], {"g4:NVDA-USD": 3.0, "g4:TSLA-USD": 2.0})]


# -- the margin each leg is sized against --------------------------------------------------


class Sizing:
    apply_sizing = cli.Runtime.apply_sizing
    _clamp_leverage = cli.Runtime._clamp_leverage
    _cap_to_position_limit = cli.Runtime._cap_to_position_limit

    def __init__(self, per_cycle):
        self.config = Config(markets=[], risk=RiskConfig(), private_key="x", mode="auto-spread")
        self.config.auto_spread.markets_per_cycle = per_cycle
        self.symbols = []
        self.feed = types.SimpleNamespace(specs={}, http_price=lambda symbol: 0.0)
        self.pool = [
            types.SimpleNamespace(name=name, full_account=lambda m=m: {"margin": {"availableMargin": m}})
            for name, m in (("m1", 1000.0), ("m1s1", 800.0))
        ]
        self.seen = None

    def _size_each(self, legs, prices, margin):
        self.seen = margin


@pytest.mark.parametrize("per_cycle, expected", [
    (2, {"m1": 500.0, "m1s1": 400.0}),
    (1, {"m1": 1000.0, "m1s1": 800.0}),
])
def test_each_market_of_a_pair_is_sized_against_half_the_margin(per_cycle, expected):
    run = Sizing(per_cycle)
    run.apply_sizing()
    assert run.seen == expected


# -- stacking more groups while the margin allows -------------------------------------


def test_stacked_groups_share_accounts_until_the_last_is_released():
    pool = Pairing(pool=["master", "sub"], max_groups=3, own_tree=True,
                   owner={"master": 1, "sub": 1}, tree_roots=frozenset({"master"}))
    first, group = pool.draw(NVDA)
    second = pool.stack(Group(TSLA, group.maker, group.takers, group.shares, True))
    assert second is not None and pool.busy == {"master", "sub"}
    pool.release(first)
    assert pool.busy == {"master", "sub"}, "the stacked group still trades on them"
    pool.release(second)
    assert not pool.busy and pool.can_draw()


def test_a_pair_put_back_after_a_restart_is_counted_once():
    pool = Pairing(pool=["master", "sub"], max_groups=3, own_tree=True,
                   owner={"master": 1, "sub": 1}, tree_roots=frozenset({"master"}))
    pool.reserve(7, Group(NVDA, "master", ("sub",), (1.0,), True))
    pool.reserve(7, Group(TSLA, "master", ("sub",), (1.0,), False))
    pool.release(7)
    assert not pool.busy


def test_max_mmr_is_read_and_one_or_more_is_refused(tmp_path):
    config = load_config(write(tmp_path, "auto_spread:\n  max_mmr: 0.6\n"), require_credentials=False)
    assert config.auto_spread.max_mmr == 0.6
    with pytest.raises(ConfigError, match="max_mmr"):
        load_config(write(tmp_path, "auto_spread:\n  max_mmr: 1\n"), require_credentials=False)


def stacking(tmp_path, *, used=200.0, equity=1000.0, limit=0.6, phase=Phase.HOLD, readable=True,
             cap=3):
    obj = pair_strategy(tmp_path)
    obj.config.auto_spread.max_mmr = limit
    obj.pairing.max_groups = cap
    obj.config.auto_spread.markets_per_cycle = 1
    obj.config.markets = [LegConfig(symbol=s, size=1.0, leverage=10) for s in (NVDA, TSLA, MU)]
    obj.symbols = [NVDA, TSLA, MU]
    obj.feed = types.SimpleNamespace(specs={}, reference_price=lambda symbol: 1000.0)

    def account():
        if not readable:
            raise ConnectionError("down")
        return {"margin": {"totalMargin": equity, "unrealizedPnl": 0.0, "marginUsed": used}}

    obj.sessions = {p: types.SimpleNamespace(name=p, full_account=account) for p in ("master", "sub")}
    gid, group = obj.pairing.draw(NVDA, maker_is_buy=True)
    obj._groups = {f"g{gid}:{NVDA}": group}
    obj.state.leg(f"g{gid}:{NVDA}", NVDA).phase = phase
    obj.excluded = []

    def market(exclude=frozenset()):
        obj.excluded.append(exclude)
        return TSLA

    obj._auto_market = market
    obj.started = []

    async def run_group(group_id, group, size):
        obj.started.append((group_id, group.symbol, group.accounts))

    obj._run_group = run_group
    return obj


async def test_another_group_opens_on_the_same_accounts_while_the_margin_allows(tmp_path):
    # 20% used now; a $1,000 leg at 10x adds $100 of $1,000: 30%, within 60%.
    obj = stacking(tmp_path)
    running = set()
    assert await obj._stack_group(running, {NVDA: 1.0, TSLA: 1.0, MU: 1.0})
    await asyncio.gather(*running)
    assert obj.started == [(2, TSLA, ("master", "sub"))]
    assert obj.excluded == [frozenset({NVDA})], "never a market the accounts already trade"


@pytest.mark.parametrize("kwargs", [
    {"used": 550.0},                  # 55% + 10% would pass 60%
    {"limit": 0.0},                   # switched off
    {"phase": Phase.OPEN},            # the last group's margin is not on the books yet
    {"readable": False},              # nothing is stacked on a guess
    {"cap": 1},                       # pool.max_groups reached
])
async def test_no_group_is_stacked_when(tmp_path, kwargs):
    obj = stacking(tmp_path, **kwargs)
    assert not await obj._stack_group(set(), {NVDA: 1.0, TSLA: 1.0, MU: 1.0})
    assert not obj.started


async def test_telegram_offers_the_stacking_limit(settings_file):  # noqa: F811
    h = Live(settings_file)
    h.c.write_setting = menu.write_setting
    await h.c.press("setauto:tradfi")
    section = await h.c.press("cfg:pool")
    assert "Stack up to MMR: 0" in all_labels(section)


async def test_a_group_that_finishes_during_the_margin_read_is_not_stacked_on(tmp_path):
    # Live: "run failed (KeyError: 'g171:US500-USD')". The margin read awaits;
    # the accounts' only group finished meanwhile and was dropped from _groups.
    obj = stacking(tmp_path)
    read = obj._margin_ratio

    async def finishing(accounts, needed):
        result = await read(accounts, needed)
        obj._groups.clear()
        return result

    obj._margin_ratio = finishing
    assert not await obj._stack_group(set(), {NVDA: 1.0, TSLA: 1.0, MU: 1.0})
    assert not obj.started
