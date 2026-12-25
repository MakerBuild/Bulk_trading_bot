"""Command line entry point.

Trading is off by default: `run` will not submit a single order unless `--live`
is passed, so a config file alone cannot start trading.

This bot is mainnet-only, so `--live` is the ONLY interlock and it always
spends real funds. The mainnet banner is a warning, not a confirmation prompt,
and there is no rehearsal network to fall back to.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import copy
import logging
import logging.handlers
import os
import sys
import time

from bulk_api.common import SignatureDomain

from .accounts import (
    build_pool,
    market_data_session,
    short_pubkey,
    verify_sub_account,
)
from .chaser import Chaser
from .taking import TakerExecutor
from .console import watch_for_stop
from .config import Config, ConfigError, load_config
from .feed import MarketFeed
from .notify import AlertHandler, Notifier
from .referral import SIGNUP_URL, AccessDenied
from .referral import check_access as check_referral_access
from .window import WindowTitle
from .impact import ImpactBook
from .hedger import Hedger
from .marketdata import min_order_size, round_size
from .pairing import Pairing
from .positions import PositionBook
from . import lock
from . import proxy
from . import ratelimit
from . import screen as screen_mod
from .reconcile import (
    cancel_all_orders,
    flatten,
    flatten_by_book,
    flatten_limit,
    sweep_dust,
    sync_positions_http,
)
from .retry import describe
from .risk import RiskMonitor
from .tx import ACCEPTED, REJECTED, UNKNOWN, UNSENT
from .settings import current_leverage, set_leverage
from .sizing import InsufficientMargin, plan_sizes, resolve_notionals
from .autospread import KIND_LABELS, auto_legs, not_listed
from .state import Phase, StateStore, dry_run_path
from .ws_compat import apply_ws_compat, quieten_sdk_prints
from .strategy import Halted, Strategy, build_chase_params, build_hedge_ceilings

log = logging.getLogger("bulkdn")


# Everything printed to the console is also appended here, in the folder the
# operator already has open. A console window scrolls, and is gone when it is
# closed -- so "it stopped overnight and I don't know why" had no answer. This
# file is that answer, and it is the first thing to ask anyone for.
LOG_FILE = "logs.txt"
# Rolls at 5MB and keeps two older files. A long live run writes a few MB a day,
# so this is roughly a week of history and cannot fill a disk.
LOG_MAX_BYTES = 5 * 1024 * 1024
LOG_BACKUPS = 2

# The commands that trade, close or read the accounts, which hold bulkdn.lock
# for as long as they run -- so the menu and the Telegram service cannot work
# the same accounts at once, and an update cannot reinstall under either.
LOCKED_COMMANDS = ("run", "flatten", "status", "telegram")
# Exit code when another copy holds the lock. Not 1: the Telegram service is
# told not to restart on 1 (a setup error), and this one clears by itself once
# the other copy stops, so the service should keep trying.
EXIT_ALREADY_RUNNING = 4


# Loggers whose INFO output is bookkeeping rather than news: position reads,
# exposure sums, every order placed and every fill. About ninety lines per five
# minutes against twenty worth reading. All of it still goes to `logs.txt`,
# which is where it is wanted when something has to be reconstructed.
_QUIET_ON_SCREEN = (
    "bulkdn.chaser",
    "bulkdn.hedger",
    "bulkdn.reconcile",
    "bulkdn.risk",
)
# And the two from `strategy` that are the same kind of thing.
_QUIET_MESSAGES = ("fill on ", "reconciler corrected ")


class _ConsoleFilter(logging.Filter):
    """Keeps the screen to what a person watching would want to see.

    Anything WARNING or worse always passes: the point is to hide bookkeeping,
    not to hide trouble.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        # For a line the screen already shows in a form of its own -- a
        # startup error printed as a sentence, a settings problem drawn in a
        # box -- and that is logged only so logs.txt has it too.
        if getattr(record, "console", True) is False:
            return False
        if record.levelno >= logging.WARNING:
            return True
        if record.name in _QUIET_ON_SCREEN:
            return False
        return not record.getMessage().startswith(_QUIET_MESSAGES)


class _StatusHandler(logging.StreamHandler):
    """Prints above the status block instead of over the top of it."""

    def __init__(self, block):
        super().__init__()
        self.block = block

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.block.write_above(self.format(record))
        except Exception:  # noqa: BLE001 - logging must not take down a run
            self.handleError(record)


def set_log_level(level: str) -> None:
    """The level everything is logged at, from the settings or the flag."""
    logging.getLogger().setLevel(getattr(logging, level.upper(), logging.INFO))


class _LogFile(logging.handlers.RotatingFileHandler):
    """logs.txt, kept writing when it cannot be rotated.

    Windows refuses to rename a file another window holds open, a second copy
    of the bot's menu for one. The handler then lost every line from there on;
    now it carries on in the full file and tries again later.
    """

    RETRY_S = 60.0
    _not_before = 0.0

    @property
    def _aside(self) -> str:
        return self.baseFilename + ".turning"

    def shouldRollover(self, record) -> bool:  # noqa: N802 - logging's own name
        return time.monotonic() >= self._not_before and bool(super().shouldRollover(record))

    def doRollover(self) -> None:  # noqa: N802
        if self.stream:
            self.stream.close()
            self.stream = None
        try:
            # Asked of the file that is likely to refuse first: the older logs
            # must not move up a place for a turn that then does not happen.
            os.replace(self.baseFilename, self._aside)
            os.replace(self._aside, self.baseFilename)
            super().doRollover()
        except OSError:
            self._not_before = time.monotonic() + self.RETRY_S
        finally:
            if os.path.exists(self._aside):
                with contextlib.suppress(OSError):
                    os.replace(self._aside, self.baseFilename)
            if self.stream is None:
                self.stream = self._open()


def configure_logging(level: str, log_file: str | None = LOG_FILE) -> None:
    """Log to the console, and to `log_file` alongside it.

    The file gets full timestamps where the console gets clock time only: on
    screen the date is obvious, in a file read days later it is the point.

    The console also gets far less of it -- see `_ConsoleFilter`.

    Called first thing, before the settings are read, so that whatever stops
    a start is in the file too. The level is set again once the settings say
    what it should be. Calling it twice replaces its handlers rather than
    doubling every line.
    """
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)-8s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )
    set_log_level(level)

    # basicConfig's own handler prints straight to the stream, which would
    # scroll through the status block. Replaced rather than added to -- and
    # so are this function's own, from an earlier call.
    root = logging.getLogger()
    wanted = os.path.abspath(log_file) if log_file else None
    for handler in list(root.handlers):
        ours = isinstance(handler, _StatusHandler) or (
            isinstance(handler, logging.handlers.RotatingFileHandler)
            and handler.baseFilename == wanted
        )
        if type(handler) is logging.StreamHandler or ours:
            root.removeHandler(handler)
            if ours:
                handler.close()
    console = _StatusHandler(screen_mod.SCREEN)
    console.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)-8s %(message)s", datefmt="%H:%M:%S")
    )
    console.addFilter(_ConsoleFilter())
    root.addHandler(console)
    if log_file:
        try:
            handler = _LogFile(
                log_file,
                maxBytes=LOG_MAX_BYTES,
                backupCount=LOG_BACKUPS,
                encoding="utf-8",
            )
            handler.setFormatter(
                logging.Formatter(
                    "%(asctime)s %(levelname)-8s %(name)s: %(message)s",
                    datefmt="%Y-%m-%d %H:%M:%S",
                )
            )
            logging.getLogger().addHandler(handler)
        except OSError as exc:
            # A read-only folder or a file held open by an editor. Losing the
            # file is not a reason to refuse to trade, so this is a warning and
            # the console log carries on alone.
            logging.getLogger("bulkdn").warning(
                "could not open %s for logging (%s) -- console only", log_file, exc
            )

    # The SDK logs every frame at DEBUG, which drowns out the strategy.
    logging.getLogger("bulk_api").setLevel(logging.WARNING)
    logging.getLogger("websockets").setLevel(logging.WARNING)
    # And it prints, which no logger level can reach. Called again once the
    # SDK is fully imported -- this only reaches modules already loaded.
    quieten_sdk_prints()


# Between two HTTP requests of a startup step that sends one per market. Auto-
# spread prices and sets leverage on every listed market, and the exchange
# allows five requests a second from one address.
PER_MARKET_PACE_S = 0.25

_OPEN_PHASES = (Phase.OPEN, Phase.HOLD, Phase.EXIT, Phase.HALTED)


def _open_legs(config: Config) -> list:
    """The state file's legs with a cycle still open. Unreadable: none here."""
    try:
        legs = StateStore(config.state_file).load().legs.values()
    except RuntimeError:
        # Unreadable state stops the run a moment later, loudly, in the
        # strategy's own load. Nothing to keep here.
        return []
    return [leg for leg in legs if leg.phase in _OPEN_PHASES]


def listed_markets(config: Config) -> dict[str, dict]:
    """Every market the exchange lists, keyed by symbol. One HTTP request."""
    from bulk_api.api.bulk_http import BulkHttpClient

    info = BulkHttpClient(
        base_url=config.http_url,
        private_key=config.private_key,
        signature_domain=SignatureDomain[config.signature_domain_name],
    ).get_exchange_info()
    markets = info if isinstance(info, list) else info.get("symbols", [])
    return {m["symbol"]: m for m in markets if isinstance(m, dict) and "symbol" in m}


def choose_auto_markets(config: Config) -> None:
    """Make auto-spread's candidates this run's markets, in place.

    The run's private copy only: the settings file keeps the markets it had.
    Markets with a cycle still open are added whatever their kind, so a
    restart can finish them.
    """
    kind = config.auto_spread.markets
    keep = {leg.symbol for leg in _open_legs(config)}
    listed = listed_markets(config)
    unknown = not_listed(listed, config.auto_spread)
    if unknown:
        log.warning(
            "auto-spread: the exchange lists no market for %s -- skipped",
            ", ".join(unknown),
        )
    legs = auto_legs(config, listed, keep=keep)
    if not legs:
        which = "" if kind == "all" else KIND_LABELS[kind] + " "
        raise ConfigError(
            f"auto-spread ({KIND_LABELS[kind]}): the exchange lists no "
            f"{which}market that is trading now among the tickers in "
            "auto_spread (tradfi: / crypto:)"
        )
    config.markets = legs
    config.market_names = [f"auto_spread {leg.symbol}" for leg in legs]
    log.info(
        "auto-spread (%s): picks from %d market(s): %s",
        KIND_LABELS[kind], len(legs), ", ".join(leg.symbol for leg in legs),
    )


def open_markets(runtime) -> set[str]:
    """Every market any account of `runtime` holds a position or an order in.

    Read over HTTP, before anything connects. Nothing is raised: this only
    widens what Close all and Status look at, and a read that failed must not
    become the thing that stops the panic button.
    """
    found: set[str] = set()
    try:
        sync_positions_http(runtime.pool, runtime.book)
    except Exception as exc:
        log.warning("could not read every account's positions: %s", describe(exc))
    for held in runtime.book.snapshot().values():
        found.update(symbol for symbol, size in held.items() if size)
    for session in runtime.pool:
        try:
            orders = session.open_orders()
        except Exception as exc:
            log.warning("%s: could not list its open orders: %s", session.name, describe(exc))
            continue
        found.update(
            str(order["symbol"]) for order in orders or ()
            if isinstance(order, dict) and order.get("symbol")
        )
    return found


def closing_runtime(config: Config, dry_run: bool) -> Runtime:
    """The runtime Close all and Status act through: every key, every market.

    Every market in the settings, switched on or not -- and every other market
    an account has a position or an order in. Auto-spread trades markets that
    are not in the settings at all, and Close all used to tell the operator to
    close those on the exchange by hand.
    """
    every_market = list(dict.fromkeys(market.symbol for market in config.markets))
    runtime = Runtime(config, dry_run, symbols=every_market, trading=False)
    extra = sorted(open_markets(runtime) - set(every_market))
    if not extra:
        return runtime
    log.info("also open, not in the settings: %s", ", ".join(extra))
    # Nothing has connected yet, so this is a second discovery and no more.
    return Runtime(config, dry_run, symbols=every_market + extra, trading=False)


def drop_excluded(pool: list, config: Config) -> list:
    """The pool without the accounts switched off in `excluded_accounts`.

    An account switched off while a cycle it trades is still open stays in,
    for this run: dropping it would leave that group's position with nobody
    signing for it, which the resume logs as exposure and then skips. It
    finishes the cycle and is not drawn again -- the pairing only reserves
    what the state names.
    """
    excluded = set(config.excluded_accounts)
    busy = {
        account
        for leg in _open_legs(config)
        for account in (leg.maker, *leg.takers)
        if account
    }
    kept = []
    for session in pool:
        if session.pubkey not in excluded:
            kept.append(session)
        elif session.pubkey in busy:
            log.warning(
                "%s is switched off but has a cycle open -- kept for this run "
                "to finish it", short_pubkey(session.pubkey),
            )
            kept.append(session)
    return kept


class Runtime:
    """Wires the components together and owns their lifecycle.

    `trading=False` is for the commands that only look or close -- status,
    check, flatten. They act on EVERY key in the file, whatever the mode, and
    need no second account: closing one master's positions does not need
    anything to pair with, and a mode is a choice about what to OPEN.
    """

    def __init__(
        self,
        config: Config,
        dry_run: bool,
        symbols: list[str] | None = None,
        *,
        trading: bool = True,
    ):
        # A private copy, which is this run's plan. The sizing below replaces
        # each leg's size with what the thinnest account can carry, and a leg
        # written as a range redraws its size every cycle; the chaser, the
        # hedge ceilings and the exit sizes all read those resolved numbers
        # from here. Doing it to the caller's Config meant the caller had to
        # copy defensively before every run -- the menu did, Telegram did --
        # and a caller that forgot ran its next run on the last one's sizes.
        config = copy.deepcopy(config)
        # Auto-spread has no markets of its own until the exchange is asked
        # which are listed. A closing runtime is handed its markets.
        if trading and symbols is None and config.mode == "auto-spread":
            choose_auto_markets(config)
        self.config = config
        self.dry_run = dry_run
        # The markets this runtime subscribes to and acts on. A trading run
        # takes the enabled ones; `flatten` passes every configured market,
        # because a market switched off can still hold a position.
        self.symbols = symbols or [leg.symbol for leg in config.active_legs]

        # Must be installed before any client is constructed: it repairs fill
        # parsing and TLS handling inside the SDK itself.
        apply_ws_compat()
        # Now that the SDK is fully imported, silence the rest of its printing.
        quieten_sdk_prints()

        # Read off the master rather than configured: a sub-account has no key
        # of its own, so its pubkey is a fact about the master, not a choice
        # the operator should have to copy by hand.
        domain = SignatureDomain[config.signature_domain_name]

        # The mode is a choice of KEYS, and nothing downstream of here needs
        # to know which was made. `single` narrows the pool to one master's
        # own accounts, so every group drawn from it is inside that tree;
        # `multi` hands over every key, so a group can span two masters. The
        # drawing, the trading and the accounting are the same code either
        # way -- which is why there is no second path to keep in step.
        keys = self._keys_in_play(config) if trading else list(config.private_keys)
        # Every account under every key in play, on one socket per key.
        # Discovery is an HTTP call per key rather than something the operator
        # copies by hand: a sub-account is a fact about its master, and a list
        # typed into a file is a list that can be wrong.
        self.pool = build_pool(
            private_keys=keys,
            ws_url=config.ws_url,
            http_url=config.http_url,
            domain=domain,
            symbols=self.symbols,
            dry_run=dry_run,
        )
        # Switched-off accounts leave the pool of a run that opens positions
        # only. Status and Close all still see every account: what was
        # switched off yesterday may hold a position today.
        switched_off = 0
        if trading and config.excluded_accounts:
            before = len(self.pool)
            self.pool = drop_excluded(self.pool, config)
            switched_off = before - len(self.pool)
        # Only a run that opens positions needs two accounts. Status, check
        # and flatten used to refuse here too, so a master whose only
        # sub-account had not been created yet could not even be closed.
        if trading and len(self.pool) < 2:
            off = (
                f" ({switched_off} more switched off in 👥 Accounts / "
                "excluded_accounts)" if switched_off else ""
            )
            raise ConfigError(
                f"{config.mode} mode needs at least two accounts to pair, and "
                f"the key(s) it uses produced {len(self.pool)}{off}. Create a "
                "sub-account from Accounts Management, or switch one back on."
            )
        if trading and config.takes_liquidity and not any(
            session.pubkey == session.client.account_pubkey
            and any(
                other.client is session.client and other is not session
                for other in self.pool
            )
            for session in self.pool
        ):
            # Each group is a master and its own sub. Without one master
            # that still has a sub switched on, nothing could ever be drawn,
            # and the run would wait forever without saying why.
            raise ConfigError(
                f"{config.mode} mode pairs a master with one of its own subs, and "
                "no master switched on has a sub switched on. Switch one on in "
                "👥 Accounts."
            )
        if not self.pool:
            raise ConfigError(
                "the keys in the key file produced no accounts at all. A BULK "
                "account is created by a deposit -- make one first."
            )
        # The first two keep their old names for the commands that act on
        # one account -- status, transfer, the market feed's socket. A closing
        # runtime may have only the one.
        self.master = self.pool[0]
        self.sub1 = self.pool[1] if len(self.pool) > 1 else None
        log.info(
            "%s: %d accounts under %d key(s) on %d socket(s)",
            config.mode,
            len(self.pool),
            len(keys),
            len({id(s.client) for s in self.pool}),
        )

        self.sessions = {session.pubkey: session for session in self.pool}
        # Which key signs for which account. Derived here rather than carried
        # on the session, so the raw key stays in the few places that already
        # hold it.
        from bulk_api.common.signer import TransactionSigner

        self._key_by_master = {
            TransactionSigner(key).public_key: key for key in keys
        }
        self.notifier = Notifier(config.telegram)
        self.title = WindowTitle(cycles=config.cycles)
        self.book = PositionBook(overlay_ttl_ms=config.overlay_ttl_ms)
        self.impact = ImpactBook(config.http_url)
        # On a socket of its own; see `market_data_session`.
        self.market_data = market_data_session(
            ws_url=config.ws_url, http=self.master.http,
            symbols=self.symbols, dry_run=dry_run,
        )
        self.feed = MarketFeed(self.market_data, self.symbols)
        self.store = StateStore(config.state_file)

    @staticmethod
    def _same_tree(one, other) -> bool:
        """Whether these two accounts are signed for by the same key.

        Accounts under one key share a socket, so the client identity says
        it. The parent-child check below only means something inside a tree:
        in multi mode the second account of the pool can be another MASTER,
        and demanding that one master be a sub-account of another would fail
        a correctly configured run at startup.
        """
        return one.client is other.client

    @staticmethod
    def _keys_in_play(config: Config) -> list[str]:
        """The signing keys this run trades, which is what the mode decides.

        In single mode that is one key -- the one the operator picked, by its
        line number in the key file. Narrowing here rather than when a group
        is drawn means the other masters have no session at all: nothing
        subscribes on their behalf, nothing polls for them, and no later code
        has to remember that some accounts are present but off limits.
        """
        # `private_keys` only. Config.__post_init__ already folds a lone
        # `private_key` into it, and a second fallback here was a second rule
        # for "which keys exist" that could drift from the first.
        keys = config.private_keys
        if config.mode != "single":
            return keys
        index = max(1, config.single_master) - 1
        if index >= len(keys):
            raise ConfigError(
                f"single mode is set to master {config.single_master}, but only "
                f"{len(keys)} key(s) were loaded"
            )
        return [keys[index]]

    def load_specs(self, strict: bool = True) -> None:
        """Load market specs, and drop from this runtime any the feed dropped.

        The feed keeps its own copy of the market list, so a market it skipped
        as unlisted has to leave `self.symbols` too -- every cancel, close and
        status line below iterates that list and needs a spec for each.
        """
        self.feed.load_specs(strict=strict)
        self.symbols = [symbol for symbol in self.symbols if symbol in self.feed.specs]

    async def start(self, verify: bool = True, trading: bool = True) -> None:
        """Connect, and -- for a run that will open positions -- prepare it.

        `trading=False` is the closing path. It connects, loads the market
        specs and subscribes, and nothing else: no referral gate, no sizing
        plan, no leverage change. `flatten` went through all three, so the
        panic button could fail before sending a single cancel -- on an
        indexer outage, on an account with no free margin (which is exactly
        when you want out), or on a leverage change the exchange refused.
        Closing opens nothing, and none of them has anything to say about it.
        """
        log.info(
            # The markets are named here because the mode can come from the
            # command line, so the settings file is no longer proof of what a
            # run actually traded. This line is.
            "mainnet mode=%s master=%s sub1=%s legs=%s (%s)",
            "DRY-RUN" if self.dry_run else "LIVE",
            self.master.pubkey,
            self.sub1.pubkey if self.sub1 is not None else "-",
            ",".join(self.symbols),
            self.config.mode,
        )
        # Every step below that reads the exchange over HTTP is synchronous
        # `requests`, and runs in a worker thread rather than on the event
        # loop. On the loop it froze everything else for its whole length --
        # the referral check alone retries for up to a minute -- and in a
        # Telegram session that is the loop answering /stop. test_no_kludges
        # holds every async function in this file to it.
        await asyncio.to_thread(self.load_specs, strict=trading)

        # Orders left resting by a run that died come off first, before any
        # check below can stop this start. Recovery cancels them too, but only
        # after the referral gate, sizing and leverage -- and a restart after a
        # crash is exactly when the indexer may be down or margin short, which
        # left the dead run's orders on the book to fill with nothing hedging
        # them. The sockets are not up yet, so this goes over HTTP, and a
        # failure is logged rather than raised: it must not become the thing
        # that stops the start either.
        if trading and not self.dry_run:
            _report_cancel_failures(await cancel_all_orders(self.pool, self.symbols))

        # Before anything is placed. A gate that tripped later would abandon
        # open positions and leave the pair directional.
        if trading:
            await asyncio.to_thread(self.check_access)

        if verify and self.sub1 is not None and self._same_tree(self.master, self.sub1):
            await asyncio.to_thread(verify_sub_account, self.master, self.sub1)

        if not trading:
            await self._connect_all()
            await self.feed.subscribe()
            await asyncio.sleep(2.0)
            return

        # Curves are executor-published and change slowly, so they are read
        # once here rather than per hedge.
        if self.config.risk.max_hedge_impact_bps > 0:
            self.impact.refresh(self.symbols)
            missing = [s for s in self.symbols if not self.impact.has(s)]
            if missing:
                log.warning(
                    "no impact curve published for %s -- the hedge slippage "
                    "ceiling cannot be enforced there",
                    ", ".join(missing),
                )

        await asyncio.to_thread(self.apply_sizing)

        if not self.dry_run:
            await asyncio.to_thread(self.apply_leverage)

        await self._connect_all()
        await self.feed.subscribe()
        # Let the initial account snapshots and book updates land before any
        # decision is made on them.
        await asyncio.sleep(2.0)

    def check_access(self) -> None:
        """Refuse to start unless the master signed up under an allowed referral.

        The master is what gets checked, not the sub-account: a sub is created
        by the master and has no referral record of its own.
        """
        # Not guarded by config.access.enabled: a sealed build decides that
        # for itself, and a config flag that skips the call is the same bypass
        # as a config flag that empties the allow-list. check_access returns
        # "gating is off" on its own when the build is unsealed and the config
        # says so.
        decision = check_referral_access(self.master.pubkey, self.config.access)
        if not decision.allowed:
            raise AccessDenied(decision.reason)
        log.info("access granted: %s", decision.reason)

    async def _connect_all(self) -> None:
        """Open every socket, which is one per key rather than one per account.

        By client, so a key's accounts do not each dial the same connection.

        It used to connect `master` and `sub1`, which in a pool are BOTH on
        the first key's socket -- so every other key was never dialled at all.
        A live flatten showed it plainly: `m2: cancel-all failed: not
        connected to WebSocket`, with no drop before it, because that socket
        had never come up.

        A trading run hid it. The risk check notices a disconnected session
        and heals it, so the second socket arrived a few seconds late by way
        of the reconnect path -- spending a reconnect from the flap budget on
        a socket that had simply never been asked to connect, and leaving a
        window in which its accounts could be drawn into a group and fail
        their first order.
        """
        for session in self._one_per_socket():
            await session.connect()
        await self.market_data.connect()

    def _one_per_socket(self) -> list:
        """One session for each distinct socket, in pool order."""
        seen: set[int] = set()
        chosen = []
        for session in self.pool:
            if id(session.client) in seen:
                continue
            seen.add(id(session.client))
            chosen.append(session)
        return chosen

    async def stop(self) -> None:
        """Close every socket, which is one per key rather than one per account.

        By session would close the same socket once for each account riding
        on it; by client closes each exactly once. It used to close
        `master` and `sub1`, and in a pool those two sit on the SAME socket --
        so every key after the first was left connected, with its
        subscriptions live and nothing reading them.
        """
        for session in self._one_per_socket():
            await session.disconnect()
        market_data = getattr(self, "market_data", None)
        if market_data is not None:
            await market_data.disconnect()

    def apply_sizing(self) -> None:
        """Turn the configured sizes into sizes both accounts can carry.

        Dollar amounts are converted to quantities first, then every leg is
        weighed against the margin actually held.

        Runs in dry-run too, so a rehearsal shows the sizes a live run would
        really use rather than the ones written in the file.

        The legs are resized in place because everything downstream -- the
        chaser's targets, the hedge ceilings, the exit sizes -- reads them from
        the config, and a second source of truth for size is how the two end up
        disagreeing. It is this runtime's own copy that changes (see
        `__init__`), never the Config the caller handed in.
        """
        legs = list(self.config.active_legs)
        # Priced over HTTP, not from the feed: this runs before the WebSocket
        # is connected, so the ticker cache is still empty and every price
        # would read as zero.
        prices = {}
        for symbol in self.symbols:
            prices[symbol] = self.feed.http_price(symbol)
            if len(self.symbols) > 5:
                time.sleep(PER_MARKET_PACE_S)

        # Dollar-denominated legs become base-coin sizes here, before anything
        # weighs them against margin. After this every leg has a `size`.
        resolve_notionals(legs=legs, specs=self.feed.specs, prices=prices)

        # Every account in the pool. Any of them can be drawn as the maker
        # of the next group, so the thinnest one is what the cycle has to fit
        # inside -- and reading only the named pair meant the plan was blind
        # to the account that would actually run out. Six accounts were in
        # play and two were consulted.
        margin = {}
        for session in self.pool:
            account = session.full_account().get("margin") or {}
            margin[session.name] = float(account.get("availableMargin") or 0.0)

        self._clamp_leverage(legs)
        if self.config.mode == "auto-spread":
            if self.config.auto_spread.markets_per_cycle == 2:
                # A pair holds two markets at once on every account, so each
                # market is sized against half of what the account has.
                margin = {name: value / 2 for name, value in margin.items()}
                log.info("sizing: pairs -- each market against half of each account's margin")
            self._size_each(legs, prices, margin)
            self._cap_to_position_limit(legs, prices)
            return

        plan = plan_sizes(
            legs=legs,
            specs=self.feed.specs,
            prices=prices,
            available_margin=margin,
            max_margin_fraction=self.config.max_margin_fraction,
        )

        for leg, sized in zip(legs, plan.legs, strict=True):
            leg.size = sized.actual
            # The per-order cap must come down with the leg, or it stops
            # capping anything.
            leg.max_order_size = min(leg.max_order_size, sized.actual)
        self._cap_to_position_limit(legs, prices)

        # Named, because with a pool the interesting figure is which account
        # is holding everyone back, and a list of ten is read by nobody.
        thinnest = min(margin, key=margin.get)
        log.info(
            "sizing: %s  (thinnest of %d accounts: %s $%s)",
            plan.describe(),
            len(margin),
            thinnest,
            f"{margin[thinnest]:,.2f}",
        )

    def _clamp_leverage(self, legs: list) -> None:
        """Cut each leg's leverage to its market's own ceiling, as the settings
        screen says it is. Before sizing, which reckons margin with it."""
        for leg in legs:
            ceiling = self.feed.specs[leg.symbol].max_leverage
            if leg.leverage is not None and ceiling and leg.leverage > ceiling:
                log.warning("%s: leverage %g cut to %g, the most the market allows",
                            leg.symbol, leg.leverage, ceiling)
                leg.leverage = ceiling

    def _cap_to_position_limit(self, legs: list, prices: dict) -> None:
        """Keep every position below `risk.max_position_usd`.

        A size above it used to be opened as asked, and then the risk check
        halted the run and closed everything at market.
        """
        limit = self.config.risk.openable_usd
        for leg in legs:
            price = prices.get(leg.symbol) or 0.0
            if not leg.enabled or leg.size * price <= limit:
                continue
            spec = self.feed.specs[leg.symbol]
            capped = round_size(limit / price, spec)
            if capped < min_order_size(spec, price):
                raise ConfigError(
                    f"risk.max_position_usd ({self.config.risk.max_position_usd:g}) is too low to "
                    f"open the smallest order in {leg.symbol}"
                )
            log.warning(
                "%s: size cut from $%s to $%s to stay below risk.max_position_usd",
                leg.symbol, f"{leg.size * price:,.0f}", f"{capped * price:,.0f}",
            )
            leg.size = capped
            leg.max_order_size = min(leg.max_order_size, capped)

    def _size_each(self, legs: list, prices: dict, margin: dict) -> None:
        """Auto-spread's sizing: every market against the margin on its own.

        A group trades one market, and an account is in one group at a time,
        so no account ever carries two of these at once -- weighing them as
        one cycle, as the other modes weigh their markets, would cut each to
        a twentieth. A market the margin cannot open even its minimum in is
        switched off for this run rather than stopping it.
        """
        kept = []
        for leg in legs:
            try:
                plan = plan_sizes(
                    legs=[leg],
                    specs=self.feed.specs,
                    prices=prices,
                    available_margin=margin,
                    max_margin_fraction=self.config.max_margin_fraction,
                )
            except InsufficientMargin as exc:
                log.warning("auto-spread: %s left out of this run -- %s", leg.symbol, describe(exc))
                leg.enabled = False
                continue
            sized = plan.legs[0]
            leg.size = sized.actual
            leg.max_order_size = min(leg.max_order_size, sized.actual)
            kept.append(plan.describe())
        if not kept:
            raise InsufficientMargin(
                "auto-spread: the margin held cannot open the minimum order in any "
                "of its markets -- deposit, or raise leverage"
            )
        thinnest = min(margin, key=margin.get)
        log.info(
            "sizing, each market on its own: %s  (thinnest of %d accounts: %s $%s)",
            "; ".join(kept), len(margin), thinnest, f"{margin[thinnest]:,.2f}",
        )

    def _key_for(self, session) -> str:
        """The signing key that owns this account.

        Accounts under one key share a socket, and that socket knows the
        master it was opened for -- which is the public half of the key that
        signs for every account on it.
        """
        return self._key_by_master[session.client.account_pubkey]

    def apply_leverage(self) -> None:
        """Set each leg's configured leverage on every account in the pool.

        Every account, because any of them can be drawn as the maker or a
        hedger of the next group. Setting only the named pair left the rest
        at whatever they happened to carry, and leverage is what decides how
        much margin a position ties up: the plan and the accounts were then
        working from different numbers.

        Sub-accounts copy the master's settings at creation and are independent
        afterwards, so each account is set explicitly rather than assuming the
        child inherited anything.

        Only what differs is sent. `_clamp_leverage` has already cut each to
        the most its market allows.
        """
        wanted = {
            leg.symbol: leg.leverage
            for leg in self.config.active_legs
            if leg.leverage is not None
        }
        if not wanted:
            return

        for session in self.pool:
            current = current_leverage(session.full_account())
            for symbol, value in wanted.items():
                if current.get(symbol) == value:
                    continue
                result = set_leverage(
                    http_url=self.config.http_url,
                    # The key that owns this account, not the first in the
                    # file. Leverage decides how much margin a position ties
                    # up, so an account left at whatever it happened to have
                    # is an account whose share of the cycle was planned
                    # against the wrong number -- and a request signed by a
                    # key that does not own it would simply be refused.
                    private_key=self._key_for(session),
                    domain=SignatureDomain[self.config.signature_domain_name],
                    symbol=symbol,
                    leverage=value,
                    account=session.pubkey,
                )
                if len(wanted) > 5:
                    time.sleep(PER_MARKET_PACE_S)
                if result.ok:
                    log.info(
                        "%s: %s leverage %s -> %s",
                        session.name,
                        symbol,
                        current.get(symbol, "unset"),
                        value,
                    )
                else:
                    raise RuntimeError(
                        f"{session.name}: could not set {symbol} leverage to "
                        f"{value}: {result.response_json}"
                    )

    def build_strategy(self) -> Strategy:
        hedger = Hedger(
            book=self.book,
            sessions=self.sessions,
            specs=self.feed.specs,
            tolerance_lots=self.config.hedge_tolerance_lots,
            max_hedge_size=build_hedge_ceilings(self.config),
            in_flight_ttl_ms=self.config.overlay_ttl_ms,
            impact=self.impact,
            max_impact_bps=self.config.risk.max_hedge_impact_bps,
            feed=self.feed,
        )
        taking = self.config.takes_liquidity
        if taking:
            # Nothing rests in this mode: the opener takes, the partner hedges.
            chaser = TakerExecutor(
                sessions=self.sessions,
                feed=self.feed,
                book=self.book,
                params=build_chase_params(self.config),
                settings=self.config.taking,
                price_stale_timeout_s=self.config.risk.price_stale_timeout_s,
                max_net_exposure_usd=self.config.risk.max_net_exposure_usd,
            )
        else:
            chaser = Chaser(
                sessions=self.sessions,
                feed=self.feed,
                book=self.book,
                params=build_chase_params(self.config),
                price_stale_timeout_s=self.config.risk.price_stale_timeout_s,
            )
        risk = RiskMonitor(
            config=self.config.risk,
            book=self.book,
            feed=self.feed,
            sessions=self.sessions,
            symbols=self.symbols,
            watch=[self.market_data],
        )
        strategy = Strategy(
            config=self.config,
            master=self.master,
            sub1=self.sub1,
            feed=self.feed,
            book=self.book,
            hedger=hedger,
            chaser=chaser,
            risk=risk,
            store=self.store,
            state=self.store.load(),
            notifier=self.notifier,
            title=self.title,
            sessions=self.pool,
        )
        # Built here rather than inside Strategy so the accounts it draws
        # from are exactly the sessions that exist -- a pool listing an
        # account with no session would draw a group nothing could trade.
        # The mode already narrowed those sessions, so this is the same call
        # whichever mode is running.
        strategy.pairing = Pairing(
            pool=[session.pubkey for session in self.pool],
            max_groups=self.config.max_groups,
            # One partner per group in delta-neutral mode: a master and one sub.
            max_takers=1 if taking else self.config.max_takers,
            # Sessions under one key share a socket, so the client is the
            # master -- the same fact Strategy._trees groups by.
            owner={session.pubkey: id(session.client) for session in self.pool},
            own_tree=taking,
            # The socket is opened for its master, so a session whose pubkey
            # is its socket's account is that master.
            tree_roots=frozenset(
                session.pubkey for session in self.pool
                if session.pubkey == session.client.account_pubkey
            ),
        )
        strategy.transfer = self._transfer
        return strategy

    def _transfer(self, src: str, dst: str, amount: float) -> tuple[str, str]:
        """Move margin between two accounts of one master. (outcome, detail).

        Blocking. Signed by the key that owns both ends, as every transfer is.
        """
        from bulk_api.common import SignatureDomain

        from .subaccounts import submit_transfer

        _result, outcome, detail = submit_signed(
            submit_transfer,
            http_url=self.config.http_url,
            private_key=self._key_for(self.sessions[src]),
            domain=SignatureDomain[self.config.signature_domain_name],
            from_pubkey=src,
            to_pubkey=dst,
            margin_amount=amount,
        )
        return outcome, detail


# -- commands --------------------------------------------------------------


def _stop_banner() -> list[str]:
    """What the stop key does, naming the menu item that closes positions.

    The item is looked up rather than typed. The banner said `6. Close All
    Positions` as a literal, and a menu that gains or reorders an item then
    sends the operator -- at exactly the moment they want out -- to the wrong
    number. Imported here rather than at the top because `menu` imports this
    module; see `main`.
    """
    from .menu import CLOSE_ALL_LABEL, main_item

    return [
        "S  --  stop and cancel",
        "",
        "Stops every leg at the next tick and pulls every resting",
        "order, then returns to the menu. Open positions are left",
        f"as they are -- close them with `{main_item(CLOSE_ALL_LABEL)}`.",
    ]


def _print_stop_banner() -> None:
    """The one control available while the run has the terminal.

    Measured rather than typed: hand-aligned box borders drift the moment a
    line is edited, and a crooked box is the first thing read as "unfinished".
    """
    lines = _stop_banner()
    width = max(len(line) for line in lines) + 4
    rule = "  +" + "-" * width + "+"
    print()
    print(rule)
    for line in lines:
        print("  |  " + line.ljust(width - 2) + "|")
    print(rule)
    print()


async def cmd_run(config: Config, dry_run: bool, *, on_strategy=None) -> int:
    """Run the strategy until its target, a stop, or a halt.

    `on_strategy` is handed the Strategy once it is built, for a caller that
    has to reach into a run it did not start by hand -- the Telegram control
    loop, which answers /status and /stop from it.
    """
    # Built in a worker thread: finding the accounts is an HTTP call per key.
    runtime = await asyncio.to_thread(Runtime, config, dry_run)
    # For the whole run, startup included: the lines that need a person --
    # a crash, a close that failed -- reach Telegram and not only the log.
    alerts = AlertHandler(runtime.notifier)
    alerts.attach(log)
    try:
        return await _run(runtime, config, dry_run, on_strategy)
    finally:
        alerts.detach(log)


async def _run(runtime: Runtime, config: Config, dry_run: bool, on_strategy=None) -> int:
    if dry_run:
        # Its own file, and an empty one every time. Nothing a dry run
        # records exists on the exchange, so there is nothing in it for a
        # later run -- live or dry -- to resume.
        path = dry_run_path(config.state_file)
        with contextlib.suppress(FileNotFoundError):
            os.remove(path)
        runtime.store = StateStore(path)
    await runtime.start()
    strategy = runtime.build_strategy()
    if on_strategy is not None:
        on_strategy(strategy)
    await runtime.notifier.run_started(
        endpoint=config.http_url,
        master=runtime.master.pubkey,
        sub1=runtime.sub1.pubkey,
        dry_run=dry_run,
    )
    _print_stop_banner()
    # The banner scrolls away within a minute, so the reminder lives in the
    # title bar, which does not.
    runtime.title.set_hint("S = stop")
    # Started before the legs and cancelled after them, so the key works for the
    # whole run including the recovery pass at the start.
    stopper = asyncio.create_task(watch_for_stop(strategy.request_stop))
    try:
        await strategy.run()
        if strategy.stop_reason:
            log.info("stopped on request -- see above for what is still open")
            runtime.title.set_phase("stopped")
            return 0
        log.info("all cycles complete")
        runtime.title.set_phase("done")
        await runtime.notifier.run_finished(
            cycles=strategy.state.cycle_index, detail=await strategy.progress_detail()
        )
        return 0
    except Halted as exc:
        # The halt itself was already reported from _trigger_halt, which fires
        # before the flatten so the alert does not wait on it.
        log.critical("halted: %s", describe(exc))
        return 2
    except KeyboardInterrupt:
        return 130
    except Exception:
        # Logged rather than only raised, so the traceback reaches the log file
        # and not just the console window that is about to close.
        log.exception("run failed", extra={"alert": True})
        raise
    finally:
        stopper.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await stopper
        try:
            await runtime.stop()
        finally:
            # Cycle reports and halt alerts go out in the background.
            # asyncio.run cancels anything still pending the moment this
            # returns, so the last of them -- often the one that matters --
            # gets a few seconds to land. In a `finally` of its own: a socket
            # that failed to close used to skip this, and the halt alert that
            # explained the failure was cancelled unsent.
            await runtime.notifier.drain()


def _report_cancel_failures(failures) -> bool:
    """Say, loudly, which accounts' cancel-all failed. True when any did.

    `cancel_all_orders` returns its failures as (session, exception) pairs;
    an older build returned None, which is read as "none failed". CRITICAL
    and marked as an alert, because a resting order nobody cancelled is an
    unhedged fill waiting to happen.
    """
    for session, exc in failures or ():
        log.critical(
            "%s: could not cancel its orders: %s", session.name, describe(exc),
            extra={"alert": True},
        )
    return bool(failures)


async def cmd_flatten(
    config: Config, dry_run: bool, *, limit: bool = False, timeout_s: float = 300.0,
    by_book: bool = False,
) -> int:
    """Cancel everything and close both accounts, reduce-only.

    `by_book` closes the way a delta-neutral group exits: IOC slices sized to
    the book and inside `taking`'s spread and slippage limits, each hedged on
    the other account at once (`flatten_by_book`). It too can run out of time.

    `limit` posts resting orders at the front of the book instead of taking the
    spread. It is the cheaper close and the slower one, and it can run out of
    time -- in which case the state is still reset and the positions are still
    reported, so the operator can follow up at market.

    Returns 1 when a limit close ran out of time with positions still open.
    "I could not finish" and "you are flat" must not share an exit code: this
    command is the panic button, and something scripted on top of it would
    otherwise read a timeout as success and stop watching.
    """
    # Every market in the settings, switched on or not, and every other one
    # with something open. It took the enabled ones only and then reset the
    # state, so a market turned off with a position still open was left on
    # the exchange and forgotten; auto-spread's markets were left the same way.
    # Every key, whatever the mode. In single mode the trading runtime holds
    # one master's accounts only, and closing through it left every other
    # master's positions open -- and then reset the state to IDLE as if they
    # were not there.
    runtime = await asyncio.to_thread(closing_runtime, config, dry_run)
    await runtime.start(verify=False, trading=False)
    closed = True
    try:
        # Every account, not the first two. This is the panic button, and in
        # pool mode those two are two of however many the keys produced --
        # leaving a resting order on the rest is leaving an unhedged fill
        # waiting to happen on an account nobody is watching any more.
        cancel_failed = _report_cancel_failures(
            await cancel_all_orders(runtime.pool, runtime.symbols)
        )
        if by_book:
            closed = await flatten_by_book(
                runtime.sessions,
                runtime.book,
                runtime.feed,
                runtime.symbols,
                settings=config.taking,
                max_net_exposure_usd=config.risk.max_net_exposure_usd,
                timeout_s=timeout_s,
                dry_run=dry_run,
            )
        elif limit:
            # From the first market switched on. `markets[0]` is whatever
            # happens to be first in the file, and it may be one switched off
            # months ago with a setting nobody has looked at since. One value
            # for every market because flatten_limit takes one.
            tuned = [m for m in config.markets if m.enabled] or list(config.markets)
            closed = await flatten_limit(
                runtime.sessions,
                runtime.book,
                runtime.feed,
                runtime.symbols,
                improve_ticks=tuned[0].improve_ticks,
                timeout_s=timeout_s,
            )
        else:
            await flatten(
                runtime.sessions, runtime.book, runtime.feed, runtime.symbols
            )
        if closed:
            # What is left under the market's minimum order: no order of its
            # own size is accepted, so it is grown past the minimum and closed
            # whole. Not after a limit close that ran out of time -- real
            # positions are still open then, and dust is the least of them.
            dust = await sweep_dust(
                runtime.sessions, runtime.book, runtime.feed, runtime.symbols
            )
            if dust:
                print("")
                print("  Still open, under the market's minimum order: " + ", ".join(dust))
                print("  Worth under a dollar each. Run Close All again to retry.")

        # A market this runtime could not take on -- delisted, or opened
        # after the read above -- cannot be closed from here: there is no
        # spec for it to size an order with. Said loudly, and the state is
        # kept, rather than reporting flat over a position that is not.
        elsewhere = {
            f"{runtime.sessions[account].name} {symbol} {size:+g}"
            for account, held in runtime.book.snapshot().items()
            for symbol, size in held.items()
            if symbol not in runtime.symbols and size and account in runtime.sessions
        }
        if elsewhere:
            print("")
            print("  STILL OPEN in markets this could not close:")
            for line in sorted(elsewhere):
                print(f"    {line}")
            print("  Close these on the exchange by hand. The state is kept.")
            return 1
        if cancel_failed:
            # An order that could not be cancelled may still be resting, and
            # can fill after the close with nothing hedging it. Reporting flat
            # -- and resetting the state that remembers the run -- would tell
            # the operator to stop looking at exactly the account to look at.
            print("")
            print("  Some orders could NOT be cancelled -- see the lines above.")
            print("  They may still be resting. Run Close All again, or cancel")
            print("  them on the exchange by hand. The state is kept.")
            return 1

        state = runtime.store.load()
        # Legs, not the summary: a leg can hold an order id with the pair
        # reading IDLE, and leaving that behind is what made a flatten look
        # like it had done nothing.
        needs_reset = (
            state.summary_phase != Phase.IDLE or state.legs or state.has_baseline
            or state.run_started_at > 0
        )
        if dry_run and needs_reset:
            # A dry run submits nothing, and the state file is something. It
            # used to be cleared anyway, so `flatten` without `--live` said it
            # would change nothing and then cleared the halt that was stopping
            # the bot from starting -- which is the one change that mattered.
            log.info(
                "dry run -- the state still records %s. Re-run with --live to "
                "clear it.",
                state.halted_reason or state.summary_phase.name,
            )
        elif needs_reset:
            state.phase = Phase.IDLE
            state.halted_reason = None
            state.hold_until = 0.0
            state.legs = {}
            # This is the "start over" command, so the execution target starts
            # over with it. Without this, resuming after a flatten would carry
            # the interrupted run's spend into what the operator reads as a
            # fresh one.
            state.remember_run(time.time())
            state.clear_baseline()
            runtime.store.save(state)
            log.info("state reset to IDLE")
        else:
            log.info("state was already IDLE -- nothing to reset")

        if not closed:
            print("")
            if by_book:
                print("  Close by book ran out of time -- positions are STILL OPEN:")
                print("  the spread stayed wider than taking.max_spread_bps, or the")
                print("  book too thin. Run it again, or close at market.")
            else:
                print("  Limit close ran out of time -- positions are STILL OPEN.")
                print("  The orders have been cancelled. Run it again, or close")
                print("  at market if you need to be flat now.")
            return 1
        return 0
    finally:
        await runtime.stop()


async def cmd_status(config: Config) -> int:
    """Read-only: print positions, open orders, and persisted state."""
    # The same markets and keys `flatten` closes. A market turned off with a
    # position still open, or one auto-spread picked, is exactly what someone
    # reading `status` needs to see. Every key too: a status that answers for
    # one master in single mode says nothing about the others.
    runtime = await asyncio.to_thread(closing_runtime, config, True)
    # Not strict: one delisted or misspelled market must not hide the rest.
    await asyncio.to_thread(runtime.load_specs, strict=False)
    switched_off = {m.symbol for m in config.markets if not m.enabled}

    # Every account, not the named pair. `status` is what an operator reads
    # to decide whether anything is open, and answering for two accounts out
    # of six is answering the wrong question confidently.
    await asyncio.to_thread(sync_positions_http, runtime.pool, runtime.book)
    state = runtime.store.load()

    print(f"endpoint     : {config.http_url}")
    print(f"mode         : {config.mode}")
    print(f"accounts     : {len(runtime.pool)} on {len({id(s.client) for s in runtime.pool})} socket(s)")
    for session in runtime.pool:
        print(f"  {session.name:<6} {session.pubkey}")
    # Per leg, because they no longer move together: one can be holding while
    # the other is still filling, and a single phase would hide that.
    print(f"phase        : {state.summary_phase.value}")
    for symbol in runtime.symbols:
        leg = state.leg(symbol)
        held = (
            f", {leg.hold_remaining_s() / 60:.1f} min of hold left"
            if leg.hold_remaining_s() > 0 else ""
        )
        print(f"  {symbol:10} {leg.phase.value:9} cycle {leg.cycle_index}{held}")
    if state.halted_reason:
        print(f"halted       : {state.halted_reason}")

    print("\npositions:")
    for symbol in runtime.symbols:
        sizes = {
            session.name: runtime.book.authoritative(session.pubkey, symbol)
            for session in runtime.pool
        }
        held = " ".join(
            f"{name}={size:+.8f}" for name, size in sizes.items() if size
        )
        off = "  (switched off)" if symbol in switched_off else ""
        print(
            f"  {symbol:<10} net={sum(sizes.values()):+.8f}  "
            f"{held or 'all flat'}{off}"
        )

    print("\nopen orders:")
    for session in runtime.pool:
        try:
            orders = await asyncio.to_thread(session.open_orders)
        except Exception as exc:
            print(f"  {session.name}: query failed ({exc})")
            continue
        relevant = [o for o in orders if o.get("symbol") in runtime.symbols]
        if not relevant:
            print(f"  {session.name}: none")
        for order in relevant:
            print(
                f"  {session.name}: {order.get('symbol')} "
                f"{'BUY' if order.get('isBuy') else 'SELL'} "
                f"{order.get('size')} @ {order.get('price')} oid={order.get('orderId')}"
            )
    return 0


async def cmd_check(config: Config) -> int:
    """Validate configuration and account wiring without connecting to trade."""
    runtime = await asyncio.to_thread(Runtime, config, dry_run=True, trading=False)
    await asyncio.to_thread(runtime.feed.load_specs)
    print("market specs OK")
    if runtime.sub1 is None:
        print(
            "only one account: a run needs two to pair. Create a sub-account "
            "from Accounts Management -> Create New Subaccount."
        )
        return 1
    if not Runtime._same_tree(runtime.master, runtime.sub1):
        # Nothing is wrong: in multi mode the pool's first two accounts can be
        # two different masters, and neither is the other's child.
        print("sub-account relationship: n/a -- these two are separate masters")
        return 0
    try:
        await asyncio.to_thread(verify_sub_account, runtime.master, runtime.sub1)
        print("sub-account relationship OK")
    except Exception as exc:
        print(f"sub-account check FAILED: {exc}")
        print(
            "\nIf the account does not exist yet, the master itself has to be "
            "created first by an on-chain deposit -- this bot cannot do that. "
            "Once the master is funded, run `bulkdn create-subaccount --name "
            "<name>` (or Accounts Management -> Create New Subaccount). There "
            "is nothing to copy into the settings: the bot finds sub-accounts "
            "from the master at startup."
        )
        return 1
    return 0


def _tree_holding(config: Config, pubkey: str) -> tuple[str, list[str]] | None:
    """The key whose tree holds this account, and that tree's accounts.

    Read from the exchange rather than configured, for the reason every other
    account listing is: a sub-account is a fact about its master, and a list
    typed into a file is a list that can be wrong.
    """
    from .accounts import discover_accounts

    for key in config.private_keys:
        try:
            master, children = discover_accounts(
                private_key=key, http_url=config.http_url
            )
        except Exception:  # noqa: BLE001 - a key with no account owns nothing
            continue
        accounts = [master, *children]
        if pubkey in accounts:
            return key, accounts
    return None


# -- what a signed account action actually did -------------------------------
#
# A transfer or a createSubAccount is POSTed with retries that replay the SAME
# signed body. That keeps a retry from becoming a second transfer -- and it is
# also why a failure after a replay proves nothing. The first attempt may have
# been applied and only its answer lost; the replay then comes back refused
# (nonce already used) or times out as well. "Rejected -- balances unchanged"
# was printed for all of it, and an operator who believed it and ran the
# transfer again moved the money twice.
#
# So there are four outcomes, not two. The transport layer marks a result (or
# the RetryExhausted it raises) `uncertain` when some attempt may have reached
# the exchange without an answer; this turns that into what the operator is
# told.

# The four are in tx.py, where the run's own transfers read them too.

# Exit code for "sent, but whether it took effect cannot be known from here".
# Distinct from 1 so a script -- and the menu -- can tell "refused, safe to fix
# and resend" from "check before you touch it".
EXIT_UNKNOWN = 2


def submit_signed(submit, **kwargs):
    """Run one signed account action and classify what happened.

    Returns `(result, outcome, detail)`. `result` is None when no answer came
    back at all. `outcome` is ACCEPTED; REJECTED -- the exchange answered and
    said no, with nothing lost on the way, so nothing changed; UNSENT -- it was
    never reached; or UNKNOWN.

    `uncertain` is read with getattr so a result from a transport that does not
    report it is judged on its status alone; a final 5xx is a gateway that may
    have forwarded the request, which is UNKNOWN either way.
    """
    from .retry import RetryExhausted

    try:
        result = submit(**kwargs)
    except RetryExhausted as exc:
        # No answer at all. Unknown unless the transport is sure no attempt
        # left the machine; absent the flag, assume one might have.
        if getattr(exc, "uncertain", True):
            return None, UNKNOWN, describe(exc.last)
        return None, UNSENT, describe(exc.last)
    if result.ok:
        return result, ACCEPTED, ""
    detail = f"HTTP {result.response_status} {result.response_json}"
    if getattr(result, "uncertain", False) or result.response_status >= 500:
        return result, UNKNOWN, detail
    return result, REJECTED, detail


UNKNOWN_ADVICE = (
    "The outcome is UNKNOWN: the request hit a network fault, and an attempt "
    "may already have been applied without its answer arriving. Check the "
    "balances (`bulkdn status`, or the Balance screen) BEFORE trying again, "
    "or the same money may move twice."
)


async def cmd_transfer(
    config: Config, to_pubkey: str, amount: float, from_pubkey: str | None
) -> int:
    """Move margin between the master and one of its accounts.

    The Python SDK has no signer for this action, so the wincode bytes are
    built in bulkdn/subaccounts.py and verified there against bulk-keychain.

    Defaults to sending from the master, which is the direction that matters:
    a freshly created sub-account has zero margin and cannot open a position
    until it is funded.
    """
    from bulk_api.common import SignatureDomain
    from bulk_api.common.signer import TransactionSigner

    from .subaccounts import submit_transfer

    source = from_pubkey or TransactionSigner(config.private_key).public_key

    # Which key signs this. Not the first in the file: a transfer is signed by
    # the key owning BOTH ends, so one inside the second master's tree signed
    # by the first master's key is simply refused -- and refused after the
    # operator has been told it was submitted.
    tree = await asyncio.to_thread(_tree_holding, config, source)
    if tree is None:
        print(f"\nno key in the file owns {source}. Nothing was submitted.")
        return 1
    key, accounts = tree
    if to_pubkey not in accounts:
        # Margin cannot cross from one master to another without an on-chain
        # withdrawal and deposit, which this bot cannot do. Better said here
        # than discovered from a rejection.
        print(
            f"\n{to_pubkey} is not under the same master as {source}, and "
            "margin cannot move between masters. Nothing was submitted."
        )
        return 1

    print(
        f"\ntransferring {amount} USDC\n"
        f"  from {source}\n"
        f"  to   {to_pubkey}\n"
        f"  via  {config.http_url}\n"
    )

    result, outcome, detail = await asyncio.to_thread(
        submit_signed,
        submit_transfer,
        http_url=config.http_url,
        private_key=key,
        domain=SignatureDomain[config.signature_domain_name],
        from_pubkey=source,
        to_pubkey=to_pubkey,
        margin_amount=amount,
    )

    if result is not None:
        print(f"HTTP {result.response_status}")
        print(result.response_json)
    if outcome == UNKNOWN:
        print(f"\nno confirmation ({detail}).\n{UNKNOWN_ADVICE}")
        return EXIT_UNKNOWN
    if outcome == UNSENT:
        print(f"\nthe exchange could not be reached ({detail}) -- nothing was "
              "sent, balances unchanged")
        return 1
    if outcome == REJECTED:
        print("\ntransfer rejected -- balances unchanged")
        return 1
    print("\ntransfer accepted; confirm with `bulkdn status`")
    return 0


def cmd_encrypt_key(config: Config) -> int:
    """Encrypt the key file in place, or change its password.

    The key is taken from whatever `load_config` already resolved, so this
    works on a plaintext file, on an already-encrypted one (re-encrypting it
    under a new password), and on a key supplied through the environment.
    """
    import getpass
    import sys

    from . import keystore
    from .config import PRIVATE_KEY_FILE

    if not config.private_keys:
        print("no key to encrypt")
        return 1

    if not sys.stdin.isatty():
        # getpass would fall back to an echoing read, which puts the password
        # on screen and into the scrollback.
        print("this needs a terminal to type the password into")
        return 1

    was_encrypted = keystore.is_encrypted(PRIVATE_KEY_FILE)
    count = len(config.private_keys)
    print(
        f"\n{PRIVATE_KEY_FILE} is currently "
        f"{'encrypted' if was_encrypted else 'PLAINTEXT'} and holds "
        f"{count} key{'s' if count != 1 else ''}."
    )
    print("An empty password uses a default that is published in the source:")
    print("it keeps the key off the screen and out of a backup, nothing more.\n")

    first = getpass.getpass("Enter password to encrypt privatekeys (empty for default): ")
    second = getpass.getpass("Repeat: ")
    if first != second:
        print("passwords do not match -- nothing was written")
        return 1
    password = first or keystore.DEFAULT_PASSWORD
    if not first:
        print("\nusing the default password")

    try:
        # Every key, not only the first. Writing one back would encrypt
        # the file and silently discard the rest of it -- the worst shape
        # a bug about key files can take, because it reports success and
        # the other accounts are simply gone.
        keystore.save_all(PRIVATE_KEY_FILE, config.private_keys, password)
    except keystore.KeystoreError as exc:
        print(f"failed: {exc}")
        return 1

    print(f"\n{PRIVATE_KEY_FILE} written encrypted (argon2id + xsalsa20-poly1305).")
    if not was_encrypted:
        print("The plaintext it replaced may still exist in backups or in your")
        print("shell history -- rotate the key if that matters.")
    return 0


async def cmd_create_subaccount(
    config: Config, name: str, margin_amount: float | None,
    *, private_key: str | None = None,
) -> int:
    """Create a sub-account with a hand-serialized `createSubAccount` transaction.

    The Python SDK has no signer for this action, so the wincode bytes are built
    in bulkdn/subaccounts.py.

    `private_key` picks which master owns the result. It defaults to the first
    key in the file, which is the only one there is for most operators; the
    menu passes a chosen one when the file holds several, because a
    sub-account belongs to exactly one master and there is no way to move it
    afterwards.
    """
    from bulk_api.common import SignatureDomain

    from .subaccounts import build_and_submit

    print(
        f"\nsubmitting createSubAccount(name={name!r}) to {config.http_url}\n"
        f"mainnet, domain byte {SignatureDomain[config.signature_domain_name].value}\n"
    )

    result, outcome, detail = await asyncio.to_thread(
        submit_signed,
        build_and_submit,
        http_url=config.http_url,
        private_key=private_key or config.private_key,
        domain=SignatureDomain[config.signature_domain_name],
        name=name,
        margin_amount=margin_amount,
    )

    if result is not None:
        print(f"HTTP {result.response_status}")
        print(result.response_json)

    if outcome == ACCEPTED:
        pubkey = result.sub_pubkey
        if pubkey:
            # Nothing to copy anywhere: Runtime reads the master's own record
            # to find this at startup.
            print(f"\ncreated: {pubkey}")
        else:
            # Still nothing to copy -- the bot discovers sub-accounts from the
            # master. This used to send the operator to set `sub1_pubkey`,
            # a setting no code has read for several versions.
            print(
                "\naccepted, but the response carried no pubkey -- check "
                "`bulkdn status` or the BULK UI to see it. Nothing needs adding "
                "to the settings: the bot finds it from the master on startup."
            )
        return 0

    if outcome == UNKNOWN:
        print(
            f"\nno confirmation ({detail}).\n"
            "The outcome is UNKNOWN: the request hit a network fault, and an "
            "attempt may already have created it without the answer arriving. "
            "Check `bulkdn status` or the BULK UI BEFORE trying again, or you "
            "may end up with two."
        )
        return EXIT_UNKNOWN

    if outcome == UNSENT:
        print(f"\nthe exchange could not be reached ({detail}) -- nothing was sent")
        return 1

    print(
        "\nrejected. If the message is `bad signature`, the "
        "signed bytes disagree with what the server expects. Nothing was "
        "changed on the account."
    )
    return 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="bulkdn",
        description=(
            "Delta-neutral volume bot for BULK: trades every market enabled in "
            "the settings across a pool of master and sub-accounts"
        ),
    )
    parser.add_argument("--config", default="settings.yaml", help="path to the settings file")
    parser.add_argument("--log-level", help="override the log level in the config file")
    parser.add_argument(
        "--mode",
        # `pool` is what multi was called while it was the third of three.
        # Accepted so a script written against that name keeps running.
        choices=("single", "multi", "pool", "delta-neutral", "auto-spread"),
        help=(
            "override the settings file: single trades one master and its own "
            "sub-accounts, multi trades every master and sub in one pool, "
            "delta-neutral pairs each master with a random sub of its own and "
            "only takes liquidity, auto-spread does the same on whichever market "
            "has the narrowest spread. Which markets are traded is a separate setting"
        ),
    )

    sub = parser.add_subparsers(dest="command", required=False)
    sub.add_parser("menu", help="interactive menu (default with no subcommand)")

    run = sub.add_parser("run", help="run the strategy")
    run.add_argument(
        "--live",
        action="store_true",
        help="actually submit orders (without this, orders are only logged)",
    )

    tg = sub.add_parser(
        "telegram",
        help="listen for commands from the Telegram bot in settings.yaml "
             "(/run, /stop, /close, /status)",
    )
    tg.add_argument(
        "--live", action="store_true",
        help="runs and closes started from Telegram trade real funds",
    )
    sub.add_parser("status", help="print positions, orders, and persisted state")
    sub.add_parser("check", help="validate config and account wiring")

    flat = sub.add_parser("flatten", help="cancel all orders and close all strategy positions")
    flat.add_argument("--live", action="store_true", help="actually submit the closing orders")
    flat.add_argument(
        "--limit",
        action="store_true",
        help="close with resting limit orders instead of at market: no spread "
             "and no taker fee, but it takes time and may not finish",
    )
    flat.add_argument(
        "--limit-timeout",
        type=float,
        default=300.0,
        metavar="SECONDS",
        help="how long --limit waits before giving up (default: 300)",
    )
    flat.add_argument(
        "--by-book",
        action="store_true",
        help="close in IOC slices sized to the book, inside taking's spread and "
             "slippage limits, each hedged on the other account at once",
    )
    flat.add_argument(
        "--book-timeout",
        type=float,
        default=900.0,
        metavar="SECONDS",
        help="how long --by-book waits for a spread before giving up (default: 900)",
    )

    xfer = sub.add_parser("transfer", help="move margin between master and sub-account")
    xfer.add_argument("--to", dest="to_pubkey", required=True, help="destination pubkey")
    xfer.add_argument("--amount", type=float, required=True, help="margin amount to move")
    xfer.add_argument(
        "--from", dest="from_pubkey", default=None,
        help="source pubkey (default: the master, i.e. the signing key)",
    )

    sub.add_parser("encrypt-key", help="encrypt the key file, or change its password")

    create_sub = sub.add_parser(
        "create-subaccount",
        help="create a sub-account under the master (signed by the bot itself)",
    )
    create_sub.add_argument("--name", required=True, help="sub-account name, 1-32 chars")
    create_sub.add_argument(
        "--margin-amount", type=float, default=None,
        help="initial margin to move from master (untested path; default none)",
    )

    return parser


def _startup_error(what: str, exc: Exception) -> None:
    """A reason the command cannot start: on screen as a sentence, and in the file.

    It used to be a bare print, before logging existed -- so it was nowhere
    once the window closed, which on Windows it did at once.
    """
    print(f"\n{what}: {exc}", file=sys.stderr)
    log.error("%s: %s", what, exc, extra={"console": False})


def _ready(config: Config, log_level: str | None) -> None:
    """What every command needs once the settings have been read."""
    set_log_level(log_level or config.log_level)
    # Before anything reads an account. See ratelimit for why every path
    # through the transport, the SDK's included, has to share one pace.
    ratelimit.install(config.http_url)


# Telegram control ended by an error of its own: the service starts it again.
EXIT_CRASHED = 70


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    # First, so that anything below that stops the start is in logs.txt as
    # well as on a screen that may be about to close. The settings' own
    # level is applied once they have been read.
    configure_logging(args.log_level or "INFO")

    if args.command in (None, "menu"):
        # Imported here, not at the top. `menu` is a front end over these
        # commands and calls back into them, so importing it at module
        # scope made the two mutually dependent -- and paid for with eight
        # `from .cli import ...` lines hidden inside menu's functions. One
        # deferred import in the one place that needs it costs less and
        # says which direction the dependency actually runs.
        from .menu import Settings, run_menu

        # The menu opens whatever state the settings are in. A setting it
        # cannot read is shown there, with a way to fix it -- refusing to
        # open was what sent people to a command prompt to find out why the
        # window closed.
        return run_menu(
            Settings(
                args.config,
                mode=args.mode,
                on_load=lambda config: _ready(config, args.log_level),
            )
        )

    try:
        config = load_config(
            args.config,
            require_credentials=True,
            mode=args.mode,
        )
    except ConfigError as exc:
        _startup_error("configuration error", exc)
        return 1

    # Before anything opens a socket, and after logging so the choice is on the
    # record. A bad proxy line stops the bot here rather than being ignored:
    # connecting directly from a country that blocks BULK looks exactly like the
    # exchange being down, and that is a long way to chase the wrong problem.
    try:
        proxy.configure()
    except proxy.ProxyError as exc:
        _startup_error("proxy error", exc)
        return 1

    _ready(config, args.log_level)

    dry_run = not getattr(args, "live", False)
    if not dry_run:
        log.warning("=" * 70)
        log.warning("LIVE TRADING ON MAINNET -- real funds are at risk")
        log.warning("=" * 70)

    locked = args.command in LOCKED_COMMANDS
    if locked:
        try:
            lock.acquire(args.command)
        except lock.Held as exc:
            _startup_error("already running", exc)
            return EXIT_ALREADY_RUNNING

    try:
        if args.command == "run":
            return asyncio.run(cmd_run(config, dry_run))
        if args.command == "flatten":
            return asyncio.run(
                cmd_flatten(
                    config,
                    dry_run,
                    limit=args.limit,
                    timeout_s=args.book_timeout if args.by_book else args.limit_timeout,
                    by_book=args.by_book,
                )
            )
        if args.command == "telegram":
            from .telegram_control import serve

            # With the file, so every command re-reads it -- see
            # `telegram_control.config_reloader`.
            return asyncio.run(
                serve(config, dry_run, config_path=args.config, mode=args.mode)
            )
        if args.command == "status":
            return asyncio.run(cmd_status(config))
        if args.command == "check":
            return asyncio.run(cmd_check(config))
        if args.command == "encrypt-key":
            return cmd_encrypt_key(config)
        if args.command == "transfer":
            return asyncio.run(
                cmd_transfer(config, args.to_pubkey, args.amount, args.from_pubkey)
            )
        if args.command == "create-subaccount":
            return asyncio.run(
                cmd_create_subaccount(config, args.name, args.margin_amount)
            )
    except AccessDenied as exc:
        # A refusal is an expected outcome, not a crash -- say so plainly
        # rather than unwinding a traceback over it.
        _startup_error("access denied", exc)
        print(
            "This build runs only for accounts signed up through the owner's "
            f"referral link: {SIGNUP_URL} -- open it, connect the wallet whose "
            "key is first in private_key.local, and deposit. No code to type.",
            file=sys.stderr,
        )
        return 3
    except ConfigError as exc:
        # Raised after loading too: Runtime is where the settings meet the
        # exchange -- fewer than two accounts to pair, a single_master past the
        # last key, a leverage above the market's ceiling. The same plain
        # sentence as a bad file, not a traceback through asyncio.run.
        _startup_error("configuration error", exc)
        return 1
    except KeyboardInterrupt:
        log.warning("interrupted")
        return 130
    except Exception:
        # Not 1, which tells the service there is a setting to fix first.
        if args.command != "telegram":
            raise
        log.exception("telegram control stopped on an unexpected error")
        return EXIT_CRASHED
    finally:
        if locked:
            lock.release()

    parser.error(f"unknown command {args.command}")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
