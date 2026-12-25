"""A run that fails, or loses a watcher, does not leave orders behind.

Only `Halted` and a cancellation used to pull resting orders on the way out.
Any other exception left through `finally`, which stops the hedge worker and
cancels nothing -- every other group's order stayed on the book, and a fill on
one landed with no hedge coming. And the supervisor and the hedge worker were
never awaited at all: either could die and trading carried on without it.
"""

import asyncio
import types

import pytest

from bulkdn import strategy as strategy_mod
from strategy_double import bare_strategy


def bare():
    obj = bare_strategy()
    obj._stop = asyncio.Event()
    return obj


async def forever():
    await asyncio.Event().wait()


async def test_a_supervisor_that_dies_fails_the_run():
    obj = bare()

    async def boom():
        raise RuntimeError("HTTP 429")

    leg = asyncio.create_task(forever())
    with pytest.raises(RuntimeError, match="risk supervisor died"):
        await obj._until_legs_finish(
            [leg], asyncio.create_task(boom()), asyncio.create_task(forever())
        )
    leg.cancel()


async def test_a_worker_that_quits_unasked_fails_the_run():
    obj = bare()

    async def quits():
        return None

    leg = asyncio.create_task(forever())
    with pytest.raises(RuntimeError, match="hedge worker stopped on its own"):
        await obj._until_legs_finish(
            [leg], asyncio.create_task(forever()), asyncio.create_task(quits())
        )
    leg.cancel()


async def test_a_supervisor_that_returns_after_a_halt_is_doing_its_job():
    obj = bare()

    async def halts():
        obj._stop.set()

    async def leg_body():
        await obj._stop.wait()

    await obj._until_legs_finish(
        [asyncio.create_task(leg_body())],
        asyncio.create_task(halts()),
        asyncio.create_task(forever()),
    )


async def test_a_leg_that_raises_still_raises():
    obj = bare()

    async def boom():
        raise ValueError("group failed")

    with pytest.raises(ValueError, match="group failed"):
        await obj._until_legs_finish(
            [asyncio.create_task(boom())],
            asyncio.create_task(forever()),
            asyncio.create_task(forever()),
        )


async def test_any_failure_cancels_every_resting_order(monkeypatch):
    obj = bare()
    obj.config = types.SimpleNamespace(active_legs=[])
    obj.symbols = ["BTC-USD"]
    obj.sessions = {"a": object()}
    obj._stop_requested = None
    obj._halt_reason = None
    obj.install_handlers = lambda: None
    obj._hedge_worker = forever
    obj._supervise = forever
    obj._refresh_status = forever
    obj._log_open_positions = lambda: None

    async def recover():
        raise RuntimeError("HTTP 504 in a residual sweep")

    obj._recover = recover
    cancelled = []

    async def cancel_all(sessions, symbols, **kw):
        cancelled.append(list(symbols))
        return []

    monkeypatch.setattr(strategy_mod, "cancel_all_orders", cancel_all)

    with pytest.raises(RuntimeError, match="504"):
        await obj.run()

    assert cancelled == [["BTC-USD"]], "resting orders were left on the book"


async def test_a_failed_run_hedges_what_filled_while_it_cancelled(monkeypatch):
    """The stop path hedged fills that landed during its cancel sweep; the
    failure path cancelled the same way and exited holding them."""
    obj = bare()
    obj.config = types.SimpleNamespace(active_legs=[])
    obj.symbols = ["BTC-USD"]
    obj.sessions = {"a": object()}
    obj._stop_requested = None
    obj._halt_reason = None
    obj.install_handlers = lambda: None
    obj._hedge_worker = forever
    obj._supervise = forever
    obj._refresh_status = forever
    obj._log_open_positions = lambda: None
    steps = []

    async def recover():
        raise RuntimeError("HTTP 504")

    async def cancel_all(sessions, symbols, **kw):
        steps.append(("cancel", obj._stop.is_set()))
        return []

    async def last_pass():
        steps.append(("hedge", obj._stop.is_set()))

    obj._recover = recover
    obj._last_hedge_pass = last_pass
    monkeypatch.setattr(strategy_mod, "cancel_all_orders", cancel_all)

    with pytest.raises(RuntimeError, match="504"):
        await obj.run()

    assert steps == [("cancel", True), ("hedge", True)], steps


# -- and the lines that need a person say so ---------------------------------
#
# Telegram picks its alerts by a flag on the record, not by matching the text
# of the line, so rewording a message cannot silently stop it being sent.


async def test_the_failure_line_is_marked_as_an_alert(monkeypatch, caplog):
    import logging

    obj = bare()
    obj.config = types.SimpleNamespace(active_legs=[])
    obj.symbols = ["BTC-USD"]
    obj.sessions = {}
    obj._stop_requested = None
    obj._halt_reason = None
    obj.install_handlers = lambda: None
    obj._hedge_worker = forever
    obj._supervise = forever
    obj._refresh_status = forever
    obj._log_open_positions = lambda: None

    async def recover():
        raise RuntimeError("HTTP 504")

    async def nothing():
        return None

    async def cancel_all(sessions, symbols, **kw):
        return []

    obj._recover = recover
    obj._last_hedge_pass = nothing
    monkeypatch.setattr(strategy_mod, "cancel_all_orders", cancel_all)

    with caplog.at_level(logging.CRITICAL), pytest.raises(RuntimeError):
        await obj.run()

    failed = [r for r in caplog.records if "run failed" in r.getMessage()]
    assert failed and all(getattr(r, "alert", False) for r in failed)


def test_the_halt_line_is_marked_as_an_alert(caplog):
    import logging

    obj = bare()
    obj._halt_reason = None
    obj.title = types.SimpleNamespace(halted=lambda reason: None)
    obj.notifier = types.SimpleNamespace(
        send_soon=lambda message: None, halted=lambda reason: reason
    )

    with caplog.at_level(logging.CRITICAL):
        obj._trigger_halt("hedge limit exceeded")

    halts = [r for r in caplog.records if r.getMessage().startswith("HALT:")]
    assert halts and all(getattr(r, "alert", False) for r in halts)


@pytest.mark.parametrize("stopped_first", [None, "a stop"])
async def test_a_halt_is_handled_before_anything_else(stopped_first):
    """Positions are open until it is, and an exchange in trouble answers slowly."""
    obj = bare()
    obj.config = types.SimpleNamespace(active_legs=[])
    obj.sessions = {}
    obj._stop_requested = stopped_first
    obj._halt_reason = "net exposure"
    obj.install_handlers = lambda: None
    obj._hedge_worker = obj._supervise = obj._refresh_status = forever
    steps = []

    async def nothing(*args, **kwargs):
        return None

    async def stopped(reason):
        steps.append("emergency stop")

    async def report():
        steps.append("cost")

    obj._recover = obj.capture_target_baseline = obj._until_legs_finish = nothing
    obj._dispatch_groups = nothing
    async def wound_down():
        steps.append("wind down")

    obj._wind_down = wound_down
    obj._emergency_stop, obj._final_cost_report = stopped, report
    with pytest.raises(strategy_mod.Halted):
        await obj.run()
    assert steps == ["emergency stop", "cost"]
