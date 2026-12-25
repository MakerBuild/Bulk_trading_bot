"""Faults found by reading the bot end to end: each was silent, or cost a run."""

from __future__ import annotations

import asyncio
import copy
import logging
import types

import pytest

from bulkdn import cli, notify, tg_settings
from bulkdn import telegram_control as tc
from bulkdn.config import Config, ConfigError, LegConfig, RiskConfig
from bulkdn.notify import Notifier, TelegramConfig

from test_telegram_control import Harness, button

NVDA = "NVDA-USD"


# -- numbers as people type them -------------------------------------------------------


@pytest.mark.parametrize("typed, value", [
    ("0,5", 0.5), ("2,5", 2.5), ("0,500", 0.5), ("1,500", 1500.0), ("$1,500", 1500.0),
    ("100,000.50", 100_000.5), ("1,5k", 1500.0), ("250k", 250_000.0), ("1 500", 1500.0),
    ("12,34", 12.34), ("1,234,567", 1_234_567.0),
])
def test_a_comma_is_a_decimal_point_unless_it_groups_thousands(typed, value):
    assert tg_settings.number(typed) == pytest.approx(value)


@pytest.mark.parametrize("typed", ["1,2,3", "1,5.5", "abc", "", "-1", "inf"])
def test_what_is_not_clearly_a_number_is_refused(typed):
    with pytest.raises(ValueError):
        tg_settings.number(typed)


# -- what ends a run -------------------------------------------------------------------


async def test_run_with_a_volume_still_names_the_other_limits():
    h = Harness()
    h.config.target.burn_usd, h.config.target.cycles = 50.0, 3
    ask = await h.say("/run 250k")
    assert "volume $250,000 or fees $50.00 or 3 cycle(s), whichever comes first" in ask.text


# -- sizes and leverage above their limits ---------------------------------------------


def runtime(size, limit=5000.0, leverage=10.0, price=100.0, max_leverage=25.0, min_notional=50.0):
    config = Config(
        markets=[LegConfig(symbol=NVDA, notional_usd=size, max_order_notional_usd=size, leverage=leverage)],
        risk=RiskConfig(max_position_usd=limit), private_key="x", mode="multi",
    )
    spec = types.SimpleNamespace(
        lot_size=0.01, min_notional=min_notional, tick_size=0.01, max_leverage=max_leverage, symbol=NVDA,
    )
    run = types.SimpleNamespace(
        config=config, symbols=[NVDA],
        feed=types.SimpleNamespace(specs={NVDA: spec}, http_price=lambda symbol: price),
        pool=[types.SimpleNamespace(name="m1", full_account=lambda: {"margin": {"availableMargin": 1e6}})],
    )
    for name in ("_clamp_leverage", "_cap_to_position_limit"):
        setattr(run, name, types.MethodType(getattr(cli.Runtime, name), run))
    return run


def test_a_size_above_max_position_is_cut_below_it_not_halted_on():
    run = runtime(size=8000.0)
    cli.Runtime.apply_sizing(run)
    leg = run.config.active_legs[0]
    assert leg.size * 100.0 == pytest.approx(4500.0)
    assert leg.max_order_size <= leg.size
    assert 4500.0 * 1.1 < 5000.0


def test_a_size_within_max_position_is_left_alone():
    run = runtime(size=2000.0)
    cli.Runtime.apply_sizing(run)
    assert run.config.active_legs[0].size * 100.0 == pytest.approx(2000.0)


def test_a_max_position_below_the_smallest_order_is_said_plainly():
    run = runtime(size=2000.0, limit=40.0)
    with pytest.raises(ConfigError, match="max_position_usd"):
        cli.Runtime.apply_sizing(run)


def test_leverage_above_the_market_is_cut_to_it():
    run = runtime(size=2000.0, leverage=40.0)
    cli.Runtime.apply_sizing(run)
    assert run.config.active_legs[0].leverage == 25.0


# -- messages that did not go through --------------------------------------------------


@pytest.fixture
def telegram(monkeypatch):
    monkeypatch.setattr(notify, "_RETRY_S", (0.0, 0.0, 0.0))
    posts = []

    async def post(self, session, user_id, text, *, html_mode, proxy):
        posts.append(text)
        answer = post.answers.pop(0) if post.answers else {"ok": True}
        if isinstance(answer, Exception):
            raise answer
        return answer

    post.answers = []
    monkeypatch.setattr(Notifier, "_post", post)
    return posts, post.answers


async def finished():
    while notify._RETRIES:
        await asyncio.gather(*list(notify._RETRIES))


async def test_a_halt_sent_while_the_network_is_down_arrives_later(telegram):
    posts, answers = telegram
    answers += [OSError("no network"), {"ok": False, "error_code": 429, "parameters": {"retry_after": 0}}]
    notifier = Notifier(TelegramConfig(bot_token="t", user_ids=[1]))
    await notifier.halted("the reason")
    await notifier.drain()
    await finished()
    assert len(posts) == 3 and "the reason" in posts[-1]


async def test_a_message_refused_for_good_is_not_repeated(telegram):
    posts, answers = telegram
    answers += [{"ok": False, "error_code": 403, "description": "bot was blocked by the user"}]
    await Notifier(TelegramConfig(bot_token="t", user_ids=[1])).send("hi")
    await finished()
    assert len(posts) == 1


# -- telegram control ------------------------------------------------------------------


def serve_with(monkeypatch, backlog=(), updates=()):
    said, slept = [], []
    backlog, updates = list(backlog), list(updates)

    class Poller:
        def __init__(self, token):
            pass

        async def skip_backlog(self, session):
            if backlog:
                raise backlog.pop(0)
            return 0

        async def updates(self, session):
            if not updates:
                raise asyncio.CancelledError()
            step = updates.pop(0)
            if isinstance(step, Exception):
                raise step
            return step

    class Api:
        def __init__(self, session, token):
            pass

        async def send(self, chat_id, reply):
            pass

    class Quiet:
        def __init__(self, config):
            pass

        async def send(self, text="", **kw):
            said.append(text)

        async def drain(self):
            pass

        def _redacted(self, text):
            return text

    real_sleep = asyncio.sleep

    async def sleep(seconds):
        slept.append(seconds)
        await real_sleep(0)

    monkeypatch.setattr(tc, "TelegramPoller", Poller)
    monkeypatch.setattr(tc, "BotApi", Api)
    monkeypatch.setattr(tc, "Notifier", Quiet)
    monkeypatch.setattr(tc.Controller, "weekly_loop", lambda self: real_sleep(3600))
    monkeypatch.setattr(tc.asyncio, "sleep", sleep)
    config = Harness().config
    config.telegram = types.SimpleNamespace(enabled=True, user_ids=[7], bot_token="t")
    return config, said, slept


async def test_a_server_that_boots_before_its_network_waits_for_it(monkeypatch):
    config, _said, slept = serve_with(monkeypatch, backlog=[OSError("no route"), OSError("no route")])
    with pytest.raises(asyncio.CancelledError):
        await tc.serve(config, dry_run=True)
    assert slept[:2] == [5.0, 10.0]


async def test_a_second_copy_at_the_start_is_given_a_moment_then_refused(monkeypatch):
    config, _said, _slept = serve_with(monkeypatch, backlog=[tc.PollConflict("x")] * 3)
    assert await tc.serve(config, dry_run=True) == 1


async def test_a_token_telegram_does_not_know_ends_it_at_once(monkeypatch, capsys):
    config, _said, slept = serve_with(monkeypatch, backlog=[tc.BadToken("x")])
    assert await tc.serve(config, dry_run=True) == 1
    assert not slept and "bot token" in capsys.readouterr().out


async def test_two_copies_are_reported_once_per_episode(monkeypatch):
    clash = tc.PollConflict("x")
    config, said, _slept = serve_with(monkeypatch, updates=[clash, clash, clash, [], clash])
    with pytest.raises(asyncio.CancelledError):
        await tc.serve(config, dry_run=True)
    assert len([line for line in said if "Another copy" in line]) == 2


async def test_leaving_while_a_run_is_starting_stops_it():
    h = Harness()
    ready = asyncio.Event()

    async def slow_run(config, dry_run, on_strategy=None):
        await ready.wait()
        on_strategy(h.strategy)
        await h.release.wait()
        return 0

    h.c.run_fn = slow_run
    ask = await h.say("▶️ Run")
    await h.c.press(button(ask, "▶️ Start"))
    leaving = asyncio.ensure_future(h.c.shutdown(timeout_s=5.0))
    await h.settle()
    ready.set()
    await h.settle()
    assert h.strategy.stops == ["control loop exiting"]
    h.release.set()
    await leaving


def test_a_crash_of_the_service_is_not_reported_as_a_settings_problem(monkeypatch):
    def crash(*args, **kwargs):
        raise RuntimeError("unexpected")

    monkeypatch.setattr(cli, "load_config", lambda *a, **k: types.SimpleNamespace())
    monkeypatch.setattr(cli.proxy, "configure", lambda: None)
    monkeypatch.setattr(cli, "_ready", lambda *a: None)
    monkeypatch.setattr(cli.lock, "acquire", lambda what: None)
    monkeypatch.setattr(cli.lock, "release", lambda: None)
    monkeypatch.setattr(cli, "configure_logging", lambda *a, **k: None)
    monkeypatch.setattr(tc, "serve", crash)
    assert cli.main(["telegram"]) == cli.EXIT_CRASHED != 1


# -- logs.txt --------------------------------------------------------------------------


def log_file(path):
    handler = cli._LogFile(str(path), maxBytes=200, backupCount=2, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(message)s"))
    return handler


def record(text):
    return logging.LogRecord("x", logging.INFO, "", 0, text, None, None)


def test_a_log_that_cannot_be_rotated_keeps_every_line(tmp_path, monkeypatch):
    path = tmp_path / "logs.txt"
    (tmp_path / "logs.txt.1").write_text("older", encoding="utf-8")
    handler = log_file(path)
    real = cli.os.replace

    def refuse(source, dest):
        raise PermissionError("held open by another window")

    monkeypatch.setattr(cli.os, "replace", refuse)
    for i in range(20):
        handler.emit(record(f"line {i} " + "x" * 30))
    monkeypatch.setattr(cli.os, "replace", real)
    kept = path.read_text(encoding="utf-8")
    assert all(f"line {i} " in kept for i in range(20))
    assert (tmp_path / "logs.txt.1").read_text(encoding="utf-8") == "older"

    # And turns once it may.
    handler._not_before = 0.0
    handler.emit(record("after"))
    handler.close()
    assert path.read_text(encoding="utf-8").strip() == "after"
    assert "line 19" in (tmp_path / "logs.txt.1").read_text(encoding="utf-8")
    assert not list(tmp_path.glob("*.turning"))


# -- the terminal menu -----------------------------------------------------------------


def test_the_menu_does_not_name_fixed_markets_for_auto_spread():
    from bulkdn import menu

    config = copy.deepcopy(runtime(size=100.0).config)
    assert menu._traded(config) == NVDA
    config.mode = "auto-spread"
    config.auto_spread.markets = "tradfi"
    assert menu._traded(config) == "the narrowest-spread TradFi market at each new cycle"
