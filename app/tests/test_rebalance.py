"""Levelling a master and its subs during a run (`rebalance_usd`).

A hedged pair earns on one account what it loses on the other. Once a group
has finished and two accounts of one master are further apart than the
setting, margin moves to the poorer one. Money moves here, so most of what is
checked is when it must NOT.
"""

import asyncio
import types

import pytest

from bulkdn import cli, menu, rebalance, strategy as strategy_mod
from bulkdn.config import ConfigError, load_config
from bulkdn.pairing import Group
from bulkdn.rebalance import Balance, level
from bulkdn.state import Phase
from bulkdn.tx import ACCEPTED, REJECTED, UNKNOWN

from test_auto_spread_pairs import NVDA, TSLA, pair_strategy, write
from test_telegram_settings import Live, all_labels, settings_file  # noqa: F401 - fixture


# -- the arithmetic -----------------------------------------------------------------


def test_half_the_difference_moves_to_the_poorer_account():
    assert level([Balance("m", 1000, 1000), Balance("s", 600, 600)], 300) == [("m", "s", 200.0)]


@pytest.mark.parametrize("rich, threshold", [(900, 300), (899, 300), (5000, 0)])
def test_nothing_moves_up_to_the_threshold_or_when_off(rich, threshold):
    assert level([Balance("m", rich, rich), Balance("s", 600, 600)], threshold) == []


def test_an_account_sends_no_more_than_it_can_spare():
    # $200 would level them; $50.559 is all that open positions leave free.
    assert level([Balance("m", 1000, 50.559), Balance("s", 600, 0)], 300) == [("m", "s", 50.55)]
    assert level([Balance("m", 1000, 0.5), Balance("s", 600, 600)], 300) == []


def test_several_subs_level_to_their_average():
    moves = level([Balance("m", 900, 900), Balance("a", 300, 300), Balance("b", 300, 300)], 300)
    assert moves == [("m", "a", 200.0), ("m", "b", 200.0)]


def test_a_spare_shared_by_two_receivers_is_not_spent_twice():
    moves = level([Balance("m", 900, 250), Balance("a", 300, 0), Balance("b", 300, 0)], 300)
    assert sum(amount for *_, amount in moves) == 250


@pytest.mark.parametrize("account", [{}, {"margin": None}, {"margin": {"unrealizedPnl": 1}}])
def test_an_account_without_its_margin_is_not_an_empty_one(account):
    with pytest.raises(ValueError):
        rebalance.read_balance("m", account)


# -- the setting --------------------------------------------------------------------


def test_it_is_off_unless_set(tmp_path):
    assert load_config(write(tmp_path, ""), require_credentials=False).rebalance_usd == 0
    assert load_config(write(tmp_path, "rebalance_usd: 300\n"),
                       require_credentials=False).rebalance_usd == 300
    with pytest.raises(ConfigError, match="rebalance_usd"):
        load_config(write(tmp_path, "rebalance_usd: -1\n"), require_credentials=False)


async def test_telegram_changes_it(settings_file):  # noqa: F811
    h = Live(settings_file)
    h.c.write_setting = menu.write_setting
    assert "Rebalance at $ apart: 0" in all_labels(await h.c.press("cfg:pool"))
    menu.write_setting(str(settings_file), "rebalance_usd", "300")
    assert load_config(str(settings_file), require_credentials=False).rebalance_usd == 300


# -- during a run -------------------------------------------------------------------


def running(tmp_path, *, master=1000.0, sub=600.0, threshold=300.0, dry=False,
            outcome=(ACCEPTED, "")):
    obj = pair_strategy(tmp_path)
    obj.config.rebalance_usd = threshold
    obj.equity = {"master": master, "sub": sub}
    obj.reads = 0
    client = object()

    def account(pubkey):
        def read():
            obj.reads += 1
            value = obj.equity[pubkey]
            if isinstance(value, Exception):
                raise value
            # Half of it is an open result: equity counts it, margin does not.
            return {"margin": {"totalMargin": value - 50, "unrealizedPnl": 50,
                               "transferableBalance": value - 50}}
        return read

    obj.sessions = {p: types.SimpleNamespace(name=p, pubkey=p, client=client, dry_run=dry,
                                             full_account=account(p)) for p in ("master", "sub")}
    obj.sent, obj.told = [], []

    def transfer(src, dst, amount):
        obj.sent.append((src, dst, amount))
        if isinstance(outcome, Exception):
            raise outcome
        if outcome[0] == ACCEPTED:
            obj.equity[src] -= amount
            obj.equity[dst] += amount
        return outcome

    obj.transfer = transfer
    obj._tell_rebalance = obj.told.append
    obj._rebalance_due = {"master", "sub"}
    return obj


def holding(obj, phase, group_id=1):
    group = Group(NVDA, "master", ("sub",), (1.0,), True)
    key = f"g{group_id}:{NVDA}"
    obj._groups[key] = group
    obj._group_ids[key] = group_id
    obj.pairing.reserve(group_id, group)
    obj.state.leg(key, NVDA).phase = phase


async def test_the_accounts_are_levelled_once(tmp_path):
    obj = running(tmp_path)
    await obj._rebalance()
    assert obj.sent == [("master", "sub", 200.0)]
    assert "$200.00" in obj.told[0] and "$1,000.00" in obj.told[0]
    await obj._rebalance()
    assert obj.reads == 2, "nothing is read again until another group finishes"


async def test_a_group_that_is_only_holding_is_no_obstacle(tmp_path):
    obj = running(tmp_path)
    holding(obj, Phase.HOLD)
    await obj._rebalance()
    assert obj.sent


@pytest.mark.parametrize("phase", [Phase.IDLE, Phase.OPEN, Phase.EXIT, Phase.HALTED])
async def test_it_waits_while_a_group_opens_or_closes(tmp_path, phase):
    obj = running(tmp_path)
    holding(obj, phase)
    await obj._rebalance()
    assert not obj.reads and not obj.sent
    obj.state.leg(f"g1:{NVDA}").phase = Phase.HOLD
    await obj._rebalance()
    assert obj.sent, "and does it as soon as they are quiet"


async def test_it_waits_for_a_group_drawn_but_not_started(tmp_path):
    obj = running(tmp_path)
    obj.pairing.draw(NVDA)
    await obj._rebalance()
    assert not obj.sent


@pytest.mark.parametrize("change", [
    lambda obj: setattr(obj.config, "rebalance_usd", 0.0),
    lambda obj: obj._rebalance_due.clear(),
    lambda obj: setattr(obj, "transfer", None),
])
async def test_nothing_is_read_or_sent_when(tmp_path, change):
    obj = running(tmp_path)
    change(obj)
    await obj._rebalance()
    assert not obj.reads and not obj.sent


async def test_a_run_being_stopped_moves_nothing(tmp_path):
    obj = running(tmp_path)
    obj._stop.set()
    await obj._rebalance()
    assert not obj.sent


async def test_a_dry_run_moves_nothing(tmp_path):
    obj = running(tmp_path, dry=True)
    await obj._rebalance()
    assert obj.reads and not obj.sent and not obj.told


async def test_an_unreadable_account_moves_nothing_and_is_asked_again(tmp_path):
    obj = running(tmp_path)
    obj.equity["sub"] = ConnectionError("down")
    await obj._rebalance()
    assert not obj.sent and obj._rebalance_due
    obj.equity["sub"] = 600.0
    obj._rebalanced_at = strategy_mod.NEVER
    await obj._rebalance()
    assert obj.sent == [("master", "sub", 200.0)]


async def test_an_unknown_outcome_is_not_repeated_before_a_fresh_read(tmp_path):
    obj = running(tmp_path, outcome=(UNKNOWN, "timeout"))
    await obj._rebalance()
    await obj._rebalance()
    assert len(obj.sent) == 1, "not sent again straight away"
    assert "may or may not" in obj.told[0]
    # It had gone through after all: the read says so, and nothing more moves.
    obj.equity.update(master=800.0, sub=800.0)
    obj._rebalanced_at = strategy_mod.NEVER
    await obj._rebalance()
    assert len(obj.sent) == 1 and not obj._rebalance_due


@pytest.mark.parametrize("outcome", [(REJECTED, "no"), ValueError("bad key")])
async def test_a_refusal_is_reported_and_left_until_the_next_group(tmp_path, outcome):
    obj = running(tmp_path, outcome=outcome)
    await obj._rebalance()
    obj._rebalanced_at = strategy_mod.NEVER
    await obj._rebalance()
    assert len(obj.sent) == 1 and "not moved" in obj.told[0]


async def test_accounts_of_another_master_are_never_sent_to(tmp_path):
    obj = running(tmp_path)
    obj.sessions["sub"].client = object()
    await obj._rebalance()
    assert not obj.reads and not obj.sent


async def test_a_finished_pair_asks_for_it(tmp_path):
    obj = running(tmp_path)
    obj._rebalance_due.clear()
    tasks = set()
    assert obj._draw_pair(tasks, {NVDA: 1.0, TSLA: 1.0})
    await asyncio.gather(*tasks)
    assert obj._rebalance_due == {"master", "sub"}


async def test_the_dispatcher_levels_before_it_draws_the_next_group(tmp_path):
    obj = running(tmp_path)
    obj._rebalance_due.clear()
    obj.config.target.cycles = 2
    obj.config.chase_interval_s = 0.001
    order = []
    transfer, run_leg = obj.transfer, obj._run_leg

    def noting(*args):
        order.append("transfer")
        return transfer(*args)

    async def leg(key, size, once=False):
        order.append(key)
        await run_leg(key, size, once)

    async def not_reached():
        return None

    obj.transfer, obj._run_leg, obj._target_reached = noting, leg, not_reached
    await asyncio.wait_for(obj._dispatch_groups({NVDA: 1.0, TSLA: 1.0}), timeout=5)
    assert order.index("transfer") == 2 and len(order) == 5, order


def test_the_transfer_is_signed_by_the_key_that_owns_the_accounts(monkeypatch):
    seen = {}

    def submit(**kwargs):
        seen.update(kwargs)
        return types.SimpleNamespace(ok=True)

    monkeypatch.setattr("bulkdn.subaccounts.submit_transfer", submit)
    runtime = object.__new__(cli.Runtime)
    runtime.config = types.SimpleNamespace(http_url="u", signature_domain_name="MAINNET")
    runtime._key_by_master = {"m1": "key1", "m2": "key2"}
    runtime.sessions = {"s2": types.SimpleNamespace(client=types.SimpleNamespace(account_pubkey="m2"))}
    assert runtime._transfer("s2", "m2", 12.5) == (ACCEPTED, "")
    assert (seen["private_key"], seen["from_pubkey"], seen["to_pubkey"], seen["margin_amount"]) \
        == ("key2", "s2", "m2", 12.5)
