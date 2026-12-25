"""Interactive menu.

The subcommands remain the scriptable interface; this is a front end over the
same functions, so there is no second implementation of anything.

Two rules shape it. Every action that spends money asks for confirmation
first -- the bot is mainnet-only, so there is no harmless mistake here. And an
item with no working backend says so plainly instead of appearing to work:
a menu entry that silently does nothing is worse than one that admits it.
"""

from __future__ import annotations

import asyncio
import codecs
import contextlib
import logging
import math
import os
import pathlib
import re
import shutil
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass

import requests

from .accounts import short_pubkey, unwrap_full_account
from .cli import (
    ACCEPTED,
    EXIT_UNKNOWN,
    LOG_FILE,
    UNKNOWN,
    UNKNOWN_ADVICE,
    UNSENT,
    cmd_create_subaccount,
    cmd_encrypt_key,
    cmd_flatten,
    cmd_run,
    cmd_status,
    submit_signed,
)
from .config import AUTO_SPREAD_KINDS, AUTO_SPREAD_LABELS, Config, ConfigError, LegConfig
from .config import load_config
from . import autospread
from . import tg_settings
from .rebalance import settle as _settle
from .retry import describe
from .scripts import script, venv_folder
from . import lock, proxy

log = logging.getLogger(__name__)

BOX_WIDTH = 46


class NoAccountTree(Exception):
    """The signing key has no BULK account yet, so nothing can be listed."""


# -- rendering --------------------------------------------------------------


def _box(title: str, lines: list[str]) -> str:
    """A framed menu. Grows rather than letting a long line break the frame.

    `ljust` pads but never truncates, so an entry wider than BOX_WIDTH hung
    out past the right-hand border and left the box visibly broken -- which
    is exactly what a menu looks like the day it gains a longer label. The
    width follows the content instead, and every screen that already fits
    keeps the size it always had.
    """
    width = max(BOX_WIDTH, max((len(line) for line in lines), default=0) + 4)
    top = "+" + "-" * (width - 2) + "+"
    out = [top, "|" + title.center(width - 2) + "|", top]
    for line in lines:
        out.append("| " + line.ljust(width - 4) + " |")
    out.append(top)
    return "\n".join(out)


class Cancelled(Exception):
    """Ctrl+C or end-of-input at a prompt: abandon the current action.

    An exception rather than a sentinel answer. `_ask` used to turn Ctrl+C
    into "0", which is "back" on a menu -- and a perfectly good VALUE on every
    prompt that asks for one. Ctrl+C at "new value:" wrote a burn target of 0,
    which disables the limit, and Ctrl+C at "name:" submitted a real
    createSubAccount called "0". Raising means no caller can mistake a cancel
    for an answer: whatever it was about to write or send is simply never
    reached. `run_menu` catches it and returns to the main menu.
    """


def _ask(prompt: str) -> str:
    try:
        return input(prompt).strip()
    except (EOFError, KeyboardInterrupt) as exc:
        print()
        raise Cancelled() from exc


def _confirm(what: str) -> bool:
    """Real funds are at stake, so require the word, not a keystroke."""
    print(f"\n  !!  {what}")
    print("      This is mainnet. Type 'yes' to proceed, anything else aborts.")
    try:
        return _ask("      > ") == "yes"
    except Cancelled:
        return False


def _pause() -> None:
    # Ctrl+C here means "get me out", which is where this goes anyway.
    with contextlib.suppress(Cancelled):
        _ask("\n  [enter] to return to the menu ")


# -- helpers ----------------------------------------------------------------


@dataclass(frozen=True)
class Tree:
    """One signing key, its master account, and the subs that master owns.

    Trees are kept apart rather than pooled into one list of accounts because
    the key is what makes them separate. A transfer is signed by the key that
    owns both ends, so margin cannot cross from one tree to another; and the
    exchange can only call a fill a self-trade when it can see that both sides
    belong to the same master, which across two keys it cannot.
    """

    index: int
    private_key: str
    master: str
    subs: tuple[str, ...]

    @property
    def accounts(self) -> tuple[str, ...]:
        return (self.master, *self.subs)

    def title(self, alone: bool) -> str:
        return "master" if alone else f"master {self.index}"

    def labelled(self, alone: bool) -> list[tuple[str, str]]:
        """(label, pubkey) for this tree, numbered only when there are others.

        One key is still the common case, and numbering its only master
        `master 1` would be noise about a choice the operator never made.
        """
        tag = "" if alone else f" {self.index}"
        return [(f"master{tag}", self.master)] + [(f"sub{tag}", pk) for pk in self.subs]


def _tree(config: Config, private_key: str, index: int) -> Tree:
    """Read one key's account tree from the exchange.

    Read rather than configured: the config names one sub, but the master may
    own others, and balancing has to see all of them.
    """
    from bulk_api.common.signer import TransactionSigner

    master = TransactionSigner(private_key).public_key
    body = requests.post(
        f"{config.http_url}/account",
        json={"type": "fullAccount", "user": master},
        timeout=25,
    )
    if body.status_code == 404:
        # The usual case for a fresh key, and the raw 404 explains none of it.
        # The key is named because with several in the file, "which one" is
        # the first thing the operator has to work out.
        raise NoAccountTree(
            f"no account exists on mainnet for master {short_pubkey(master)}"
            f" (key {index} in private_key.local).\n"
            "  A BULK account is created by an on-chain USDC deposit into the\n"
            "  Solana vault -- this bot cannot do that. Deposit first, then\n"
            "  Accounts Management -> Create New Subaccount."
        )
    body.raise_for_status()
    account = unwrap_full_account(body.json())
    subs = tuple(
        entry["pubkey"]
        for entry in (account.get("subAccounts") or [])
        if isinstance(entry, dict) and entry.get("pubkey")
    )
    return Tree(index=index, private_key=private_key, master=master, subs=subs)


def _trees(config: Config) -> list[Tree]:
    """Every key's tree, in the order the keys appear in the file.

    One HTTP call per key. That is the whole cost of the menu having noticed
    the other keys at all: before this it read `config.private_key`, which is
    the first line of the file, and an operator who had added a second master
    saw no sign of it anywhere -- not in the balance table, not in the history,
    not in the progress figures it was being judged against.
    """
    # `private_keys` only: Config.__post_init__ already folds a lone
    # `private_key` into it, so a fallback here would be a second rule for
    # "which keys exist" free to disagree with the first.
    return [
        _tree(config, key, index)
        for index, key in enumerate(config.private_keys, start=1)
    ]


def _accounts(config: Config) -> list[tuple[str, str]]:
    """(label, pubkey) for every account under every key."""
    trees = _trees(config)
    alone = len(trees) == 1
    return [pair for tree in trees for pair in tree.labelled(alone)]


def _transferable(config: Config, pubkey: str) -> float | None:
    """What this account could move right now, or None when it is not known.

    None, never 0.0, for a read that failed. A 429 or a 502 used to come back
    as 0.0, which is indistinguishable from an empty account -- and Balance
    then planned transfers INTO it, levelling the tree against a figure that
    was never read. The callers leave an unknown account out of the plan.
    """
    try:
        body = requests.post(
            f"{config.http_url}/account",
            json={"type": "fullAccount", "user": pubkey},
            timeout=25,
        )
        if body.status_code != 200:
            log.warning(
                "balance read for %s failed: HTTP %s",
                short_pubkey(pubkey), body.status_code,
            )
            return None
        margin = unwrap_full_account(body.json()).get("margin") or {}
        # transferableBalance, not totalMargin: margin backing an open position
        # cannot be moved, and asking to move it just gets the transfer rejected.
        return float(margin.get("transferableBalance") or 0.0)
    except (requests.RequestException, ValueError, TypeError, AttributeError) as exc:
        log.warning("balance read for %s failed: %s", short_pubkey(pubkey), describe(exc))
        return None


def _http(config: Config):
    """An authenticated HTTP client for read paths that need one."""
    from bulk_api.api.bulk_http import BulkHttpClient
    from bulk_api.common import SignatureDomain

    return BulkHttpClient(
        base_url=config.http_url,
        private_key=config.private_key,
        signature_domain=SignatureDomain[config.signature_domain_name],
    )


# -- menu items -------------------------------------------------------------


def _stop_conditions(config: Config) -> str:
    """When this run will end, in the words the confirmation shows.

    The confirmation used to say "unlimited cycle(s)" whenever `cycles` was 0
    -- which the shipped settings are -- even with a $3 burn target that would
    end the run within the hour. Every limit that applies is named, because
    "how long will this spend my money for" is the question being confirmed.
    """
    target = config.target
    limits = []
    if target.cycles:
        limits.append(f"{target.cycles} cycle(s)")
    if target.burn_usd:
        limits.append(f"${target.burn_usd:,.2f} of fees burned")
    if target.volume_usd:
        limits.append(f"${target.volume_usd:,.2f} of qualifying volume")
    if not limits:
        return "no stop condition set -- runs until you press S"
    if len(limits) == 1:
        return f"stops after {limits[0]}"
    return f"stops at {', '.join(limits[:-1])} or {limits[-1]}, whichever comes first"


def _traded(config: Config) -> str:
    """What the next run trades. Auto-spread picks; its `markets:` only size."""
    if config.mode == "auto-spread":
        kind = {"tradfi": "TradFi ", "crypto": "crypto "}.get(config.auto_spread.markets, "")
        return f"the narrowest-spread {kind}market at each new cycle"
    return ", ".join(leg.symbol for leg in config.active_legs)


def _start(config: Config) -> None:
    # Named here because the mode can also come from the command line, so the
    # settings file is not proof of what this run will trade.
    print(f"\n  {config.mode}: {_traded(config)}")
    print(f"  {_stop_conditions(config)}")
    print("\n  1. dry run  -- connects and logs, submits nothing")
    print("  2. live     -- REAL FUNDS")
    print("  0. back")
    print("\n  Once it is running, press S to stop and cancel -- you do not")
    print("  need a second window, and you do not need to close this one.")
    choice = _ask("\n  > ")
    if choice == "1":
        asyncio.run(cmd_run(config, dry_run=True))
    elif choice == "2":
        if _confirm(f"Start LIVE trading, {config.mode} mode, on "
                    f"{_traded(config)}: "
                    f"{_stop_conditions(config)}; "
                    f"{config.hold_minutes} min hold per cycle."):
            asyncio.run(cmd_run(config, dry_run=False))
        else:
            print("  aborted")
    _pause()


def _telegram(config: Config, config_path: str | None = None, mode: str | None = None) -> None:
    """Hand the bot over to Telegram until Ctrl+C.

    `config_path` is handed on so every /run, /close and /status reads the
    settings file again, as the menu does before every choice. Without it the
    service ran on the settings as they were when Telegram control started,
    however the file was edited since.
    """
    from .telegram_control import SETUP_HELP, serve

    if not config.telegram.enabled:
        print(SETUP_HELP)
        _pause()
        return
    print("\n  The bot will take commands from Telegram: /run, /stop, /close,")
    print("  /status, /log. Leave this window open; Ctrl+C returns to the menu.")
    print("\n  Start in:")
    print("  1. dry run  -- Run and Close all submit nothing")
    print("  2. live     -- Run and Close all trade REAL FUNDS")
    print("  0. back")
    print("\n  Either way the Live / Dry run button in Telegram can switch it later.")
    choice = _ask("\n  > ")
    if choice not in ("1", "2"):
        return
    live = choice == "2"
    if live and not _confirm("Let Telegram start live runs and close positions at market."):
        print("  aborted")
        _pause()
        return
    try:
        asyncio.run(serve(config, dry_run=not live, config_path=config_path, mode=mode))
    except KeyboardInterrupt:
        print("\n  Telegram control stopped.")
    _pause()


def _active_strategy(config: Config) -> None:
    asyncio.run(cmd_status(config))
    _pause()


def _logs() -> None:
    """The tail of the log file, and where to find the whole thing.

    Here so that "send me your logs" needs no explanation of where they are:
    the path is printed even when the file does not exist yet.
    """
    path = pathlib.Path(LOG_FILE).resolve()
    print(f"\n  {path}")

    if not path.exists():
        print("\n  No log file yet -- it is written the first time the bot runs.")
        _pause()
        return

    if path.stat().st_size == 0:
        print("\n  Empty so far. It fills up as the bot runs.")
        _pause()
        return

    print(f"  {_human_size(path.stat().st_size)}\n")
    try:
        # Read as bytes from the end: a long run's log is megabytes, and there
        # is no reason to pull all of it into memory to show the last screen.
        with open(path, "rb") as handle:
            handle.seek(0, 2)
            size = handle.tell()
            handle.seek(max(0, size - 16_000))
            tail = handle.read().decode("utf-8", errors="replace")
    except OSError as exc:
        print(f"  could not read it: {exc}")
        _pause()
        return

    lines = tail.splitlines()
    if size > 16_000 and lines:
        lines = lines[1:]  # the first line is probably cut in half
    for line in lines[-40:]:
        print(f"  {line}")
    print("\n  Open the file itself for everything above this.")
    _pause()


def _history(config: Config) -> None:
    """Recent fills for every account in the tree, with volume and fees.

    Volume and fees are summed from the fills themselves rather than tracked
    separately, so the numbers cannot drift from what the exchange recorded.
    """
    from .fees import Realised, burned_usd, fills_page

    http = _http(config)
    trees = _trees(config)
    alone = len(trees) == 1
    # Each account carries the set the exchange can see it belongs to: its own
    # master's tree, and not the accounts under some other key.
    walk = [
        (set(tree.accounts), label, pubkey)
        for tree in trees
        for label, pubkey in tree.labelled(alone)
    ]
    grand = Realised()
    # Spans every account of every key: a trade we were both sides of appears
    # in both histories, and the grand total must count it once.
    seen: set = set()

    for kin, label, pubkey in walk:
        print(f"\n  {label} {short_pubkey(pubkey)}")
        try:
            # Raw dicts, not the SDK's parsed model -- see fees.fills_page.
            rows, _ = fills_page(http, pubkey, limit=20, cursor=None)
        except Exception as exc:
            print(f"    query failed: {exc}")
            continue

        if not rows:
            print("    no fills")
            continue

        print(f"    {'symbol':<10} {'side':<5} {'size':>12} {'price':>12} {'fee':>10}")
        for fill in rows:
            side = "buy" if fill.get("isBuy") else "sell"
            print(
                f"    {str(fill.get('symbol', '?')):<10} {side:<5} "
                f"{float(fill.get('amount') or 0):>12.6f} "
                f"{float(fill.get('price') or 0):>12.3f} "
                f"{float(fill.get('fee') or 0):>10.4f}"
            )
        # Twice, deliberately. The printed line is this account's own view
        # of its fills; the grand total is the deduplicated walk. Handing the
        # `seen` set to the line as well would make the second account of a
        # self-trade report volume its history plainly shows.
        totals = Realised.from_fills(rows, kin)
        grand = grand + Realised.from_fills(rows, kin, seen)
        print(
            f"    -- {totals.fills} fills, volume ${totals.volume_usd:,.2f}, "
            f"burned ${burned_usd(totals.fees_usd):,.4f}"
        )

    print(f"\n  volume      ${grand.volume_usd:,.2f}")
    print(f"  self-trades ${grand.self_trade_volume_usd:,.2f}  (between your own accounts)")
    print(f"  qualifying  ${grand.qualifying_volume_usd:,.2f}  (referral window)")
    print(f"  fee tier    ${grand.tier_volume_usd:,.2f}  (docs say self-trades do not count)")
    print(f"  burned      ${burned_usd(grand.fees_usd):,.4f}")
    if not alone:
        print(
            f"\n  {len(trees)} masters. A trade between two of them is not a "
            "self-trade:\n  nothing on the exchange links one master to another."
        )
    print("\n  (last 20 fills per account -- Configuration -> Progress walks it all)")
    _pause()


def _pick_tree(config: Config, what: str) -> Tree | None:
    """Which master to act on. Asks only when there is a choice to make."""
    trees = _trees(config)
    if len(trees) == 1:
        return trees[0]

    print(f"\n  under which master? ({what})")
    for tree in trees:
        owned = f"{len(tree.subs)} sub-account(s)" if tree.subs else "no sub-accounts"
        print(f"    {tree.index}. {short_pubkey(tree.master)}  {owned}")
    answer = _ask("\n  > ")
    for tree in trees:
        if answer == str(tree.index):
            return tree
    print("  aborted")
    return None


# What the exchange accepts as a sub-account name, per the prompt's own text.
SUBACCOUNT_NAME = re.compile(r"[A-Za-z0-9_-]{1,32}")


def _create_subaccount(config: Config) -> None:
    tree = _pick_tree(config, "the new sub-account belongs to one of them")
    if tree is None:
        _pause()
        return
    name = _ask("\n  name (1-32 chars, A-Z a-z 0-9 - _): ")
    if not name:
        print("  aborted")
        _pause()
        return
    if not SUBACCOUNT_NAME.fullmatch(name):
        # Checked here rather than left to the exchange: a refusal there costs
        # a signed transaction and says less.
        print("  a name is 1-32 characters of A-Z a-z 0-9 - _ -- nothing was sent")
        _pause()
        return
    # A sub-account cannot be deleted or moved to another master, so this is
    # confirmed like anything else that changes the account.
    if not _confirm(
        f"Create sub-account {name!r} under master {short_pubkey(tree.master)}. "
        "It cannot be deleted afterwards."
    ):
        print("  aborted")
        _pause()
        return

    code = asyncio.run(
        cmd_create_subaccount(config, name, None, private_key=tree.private_key)
    )
    # What the exchange said, not what was hoped. This printed "ready to use"
    # whatever came back, including after a rejection.
    if code == 0:
        print("\n  ready to use -- the bot finds it from your master on startup")
    elif code == EXIT_UNKNOWN:
        print("\n  NOT CONFIRMED -- see above, and check before creating it again")
    else:
        print("\n  not created -- see the exchange's answer above")
    _pause()


@dataclass
class MarginPlan:
    """What Balance or Collect would do, worked out before anything is sent.

    Kept apart from asking and sending so the menu and Telegram make the same
    plan from the same code. `lines` is the report as the menu prints it;
    `moves` are the transfers, each with the tree whose key signs it.
    """

    lines: list[str]
    moves: list[tuple[Tree, str, str, float]]


def plan_balance(config: Config) -> MarginPlan:
    """Even out transferable margin inside each master's own tree.

    Inside each tree, not across all of them. A margin transfer is signed by
    the key that owns both ends, so nothing can move from one master to
    another without an on-chain withdrawal and deposit -- which this bot
    cannot do. Levelling the whole pool to one figure is therefore not on
    offer here, and pretending otherwise would only produce transfers the
    exchange rejects.
    """
    trees = _trees(config)
    alone = len(trees) == 1
    lines: list[str] = []
    plan: list[tuple[Tree, str, str, float]] = []

    for tree in trees:
        accounts = tree.labelled(alone)
        if len(accounts) < 2:
            lines.append(f"\n  {tree.title(alone)} {short_pubkey(tree.master)} "
                         "owns no sub-accounts yet")
            continue

        read = [(label, pk, _transferable(config, pk)) for label, pk in accounts]
        # An account whose balance could not be read is left out, not counted
        # as empty: planning around a guessed 0 would move margin INTO it on
        # the strength of a failed request.
        unread = [(label, pk) for label, pk, bal in read if bal is None]
        balances = [(label, pk, bal) for label, pk, bal in read if bal is not None]
        for label, pk in unread:
            lines.append(f"\n  !! could not read {label} {short_pubkey(pk)} -- left out "
                         "of the plan. Try again in a minute.")
        if len(balances) < 2:
            lines.append(f"\n  {tree.title(alone)} {short_pubkey(tree.master)}: fewer than "
                         "two balances could be read, so nothing is planned for it")
            continue
        total = sum(bal for _, _, bal in balances)
        target = total / len(balances)

        lines.append(f"\n  {'account':<22} {'transferable':>14} {'delta':>12}")
        for label, pk, bal in balances:
            lines.append(
                f"  {label + ' ' + short_pubkey(pk):<22} "
                f"{bal:>14.2f} {bal - target:>12.2f}"
            )
        lines.append(
            f"\n  total {total:,.2f} across {len(balances)} accounts "
            f"-> {target:,.2f} each"
        )

        moves = _settle(balances)
        if not moves:
            lines.append("  already balanced")
            continue
        plan.extend((tree, src, dst, amount) for src, dst, amount in moves)

    return MarginPlan(lines, plan)


def _balance_subaccounts(config: Config) -> None:
    plan = plan_balance(config)
    for line in plan.lines:
        print(line)
    if not plan.moves:
        _pause()
        return

    print("\n  planned transfers:")
    for _, src, dst, amount in plan.moves:
        print(f"    {short_pubkey(src)} -> {short_pubkey(dst)}  {amount:,.2f}")

    if not _confirm(f"Submit {len(plan.moves)} transfer(s)."):
        print("  aborted")
        _pause()
        return

    _submit_plan(config, plan.moves)
    _pause()


def _submit_plan(config: Config, plan: list[tuple[Tree, str, str, float]]) -> None:
    for line in submit_plan(config, plan):
        print(line)


def submit_plan(config: Config, plan: list[tuple[Tree, str, str, float]]) -> list[str]:
    """Send a list of transfers, one at a time, and say what became of each.

    A failure used to end the loop with a traceback halfway down the list --
    the exchange timing out on the third of six transfers left the operator
    with two done, four not, and no summary saying which. Now each is caught
    on its own:

      * refused outright   the next one is still sent: each move is sized
                           from its own two balances, so one refusal does not
                           make any other one wrong.
      * outcome UNKNOWN,   the network failed under it. The rest are NOT sent:
        or unreachable     whatever broke that one is likely to break the
                           next, and a pile of unknowns is harder to check by
                           hand than one.
    """
    from .subaccounts import submit_transfer
    from bulk_api.common import SignatureDomain

    report: list[str] = []
    done: list[str] = []
    refused: list[str] = []
    unknown: list[str] = []
    for index, (tree, src, dst, amount) in enumerate(plan):
        line = f"{short_pubkey(src)} -> {short_pubkey(dst)} {amount:,.2f}"
        try:
            _result, outcome, detail = submit_signed(
                submit_transfer,
                http_url=config.http_url,
                # The owning key, not the first one in the file. A transfer
                # signed by a key that owns neither end is a transfer the
                # exchange refuses, and it would refuse it one account at a time.
                private_key=tree.private_key,
                domain=SignatureDomain[config.signature_domain_name],
                from_pubkey=src,
                to_pubkey=dst,
                margin_amount=amount,
            )
        except Exception as exc:  # noqa: BLE001 - one transfer must not lose the summary
            # Raised before anything reached the wire -- signing, serialising.
            outcome, detail = "error", describe(exc)
        if outcome == ACCEPTED:
            done.append(line)
            report.append(f"    {line}: ok")
        elif outcome in (UNKNOWN, UNSENT):
            if outcome == UNKNOWN:
                unknown.append(line)
                report.append(f"    {line}: UNKNOWN ({detail})")
            else:
                refused.append(line)
                report.append(f"    {line}: exchange unreachable, not sent ({detail})")
            skipped = [
                f"{short_pubkey(s)} -> {short_pubkey(d)} {a:,.2f}"
                for _t, s, d, a in plan[index + 1:]
            ]
            break
        else:
            refused.append(line)
            report.append(f"    {line}: refused ({detail})")
    else:
        skipped = []

    report.append(f"\n  {len(done)} done, {len(refused)} refused, {len(unknown)} unknown, "
                  f"{len(skipped)} not sent")
    for line in skipped:
        report.append(f"    not sent: {line}")
    if unknown:
        report.append(f"\n  {UNKNOWN_ADVICE}")
    return report


def plan_collect(config: Config) -> MarginPlan:
    """Sweep every sub-account's transferable margin up to its own master.

    Each tree into its own master, for the same reason Balance stays inside
    one tree: the key that signs owns both ends, and a sub under another key
    has no master here to be swept into.
    """
    trees = _trees(config)
    alone = len(trees) == 1
    lines: list[str] = []
    plan: list[tuple[Tree, str, str, float]] = []

    for tree in trees:
        if not tree.subs:
            lines.append(f"\n  {tree.title(alone)} {short_pubkey(tree.master)} "
                         "owns no sub-accounts yet")
            continue

        lines.append(f"\n  {tree.title(alone)} {short_pubkey(tree.master)}")
        lines.append(f"  {'sub-account':<22} {'transferable':>14}")
        for label, pk in tree.labelled(alone)[1:]:
            bal = _transferable(config, pk)
            if bal is None:
                # Unknown is not zero, and it is not "everything" either:
                # nothing is planned for an account that could not be read.
                lines.append(f"  {label + ' ' + short_pubkey(pk):<22} {'unreadable':>14}"
                             "  -- left out")
                continue
            lines.append(f"  {label + ' ' + short_pubkey(pk):<22} {bal:>14.2f}")
            # Floored, not rounded: rounding 10.005 up asks for a cent the
            # account does not have, and the whole transfer is refused for it.
            amount = int(bal * 100) / 100
            if amount > 0.01:
                plan.append((tree, pk, tree.master, amount))

    return MarginPlan(lines, plan)


def _collect_to_master(config: Config) -> None:
    plan = plan_collect(config)
    for line in plan.lines:
        print(line)
    if not plan.moves:
        print("\n  nothing to collect")
        _pause()
        return

    print("\n  planned transfers:")
    for _tree, src, dst, amount in plan.moves:
        print(f"    {short_pubkey(src)} -> {short_pubkey(dst)}  {amount:,.2f}")
    print(f"\n  total {sum(a for *_, a in plan.moves):,.2f}")
    print("  Margin backing an open position stays where it is -- only the")
    print("  transferable balance moves.")

    if not _confirm(f"Submit {len(plan.moves)} transfer(s) to the master account."):
        print("  aborted")
        _pause()
        return

    _submit_plan(config, plan.moves)
    _pause()


def _encrypt_key(config: Config) -> None:
    cmd_encrypt_key(config)
    _pause()


def _human_size(total: float) -> str:
    for unit in ("B", "KB", "MB"):
        if total < 1024 or unit == "MB":
            return f"{total:,.0f} {unit}" if unit == "B" else f"{total:,.1f} {unit}"
        total /= 1024.0
    return f"{total:,.1f} MB"


def _size_of(path: pathlib.Path) -> int:
    if path.is_file():
        return path.stat().st_size
    return sum(f.stat().st_size for f in path.rglob("*") if f.is_file())


def _cache_dirs(root: pathlib.Path) -> list[pathlib.Path]:
    """Compiled bytecode and lint caches.

    Worth offering because a .pyc embeds the absolute path of the source it was
    compiled from, so these carry the operator's username off the machine if the
    folder is ever shared. They regenerate on the next run, which is what makes
    them safe to remove -- unlike .venv, which is the install itself and is
    deliberately not listed here.
    """
    found = [d for d in root.rglob("__pycache__") if ".venv" not in d.parts]
    found += [d for d in root.rglob(".ruff_cache") if ".venv" not in d.parts]
    return sorted(found)


def _shown(path: pathlib.Path) -> str:
    """Relative to the project folder where possible.

    An absolute path in a delete list reads as another machine's file,
    which is alarming at exactly the wrong moment."""
    try:
        return str(path.relative_to(pathlib.Path.cwd()))
    except ValueError:
        return str(path)


def _close_log_handlers() -> None:
    """Detach the file handlers so the log file can be removed on Windows.

    Windows will not unlink a file another handle has open, and this process is
    holding one.

    Not reattached afterwards, deliberately. Someone who just erased their logs
    would not expect the file to reappear a moment later because the menu kept
    writing to it. The console still shows everything, and the next run starts
    a fresh file.
    """
    root = logging.getLogger()
    for handler in [h for h in root.handlers if isinstance(h, logging.FileHandler)]:
        root.removeHandler(handler)
        handler.close()


def _same_file(a: pathlib.Path, b: pathlib.Path) -> bool:
    """Whether two paths name the same file, however each was spelled.

    `settings.yaml`, `.\\settings.yaml` and an absolute path are all the same
    file and all reachable here, since one side comes from --config and the
    other from a listing.
    """
    try:
        return a.resolve() == b.resolve()
    except OSError:
        return False


def _delete(path: pathlib.Path, settings: pathlib.Path | None = None) -> str:
    """Remove a path -- except the two that have to keep existing.

    The key file is emptied in place: deleting it would take away the place the
    next key is pasted, and getting it back means re-running install.bat.

    The settings file is rewritten from the shipped template, for the same
    reason and one more -- "erase my data" should leave a copy that still runs,
    and a bot with no settings file does not start at all. What has to go is
    the sizes and the leverage, not the file.

    `settings` is passed in rather than inferred. This once matched any `.yaml`
    path, which meant any future yaml added to the erase list would have been
    silently overwritten with the settings template instead of deleted.
    """
    from .config import PRIVATE_KEY_FILE, PRIVATE_KEY_TEMPLATE, SETTINGS_TEMPLATE

    try:
        if path.name == PRIVATE_KEY_FILE:
            path.write_text(PRIVATE_KEY_TEMPLATE, encoding="utf-8")
            return f"  emptied {_shown(path)} -- ready for a new key"
        if path.name == proxy.PROXY_FILE:
            # Emptied rather than removed, for the same reason as the key file:
            # it is where the next one gets pasted, and the instructions inside
            # are most of what the file is.
            path.write_text(proxy.PROXY_TEMPLATE, encoding="utf-8")
            return f"  emptied {_shown(path)} -- ready for a new proxy"
        if settings is not None and _same_file(path, settings):
            template = pathlib.Path(SETTINGS_TEMPLATE)
            if not template.exists():
                return (
                    f"  FAILED  {_shown(path)}  ({_shown(template)} is missing, "
                    f"so there is nothing to reset to -- run {script('update')})"
                )
            shutil.copyfile(template, path)
            return f"  reset {_shown(path)} to the shipped defaults"
        if path.name.startswith(LOG_FILE):
            _close_log_handlers()
        if path.is_dir():
            shutil.rmtree(path)
        else:
            path.unlink()
    except OSError as exc:
        return f"  FAILED  {_shown(path)}  ({exc})"
    return f"  deleted {_shown(path)}"


def _live_cycle_warning(state_file: pathlib.Path) -> str | None:
    """Whether the state file says a cycle may still be open on the exchange.

    Read from disk rather than from the exchange: this runs without connecting,
    and a file that says OPEN is exactly the case worth warning about.
    """
    from .state import Phase, StateStore

    try:
        state = StateStore(str(state_file)).load()
    except Exception:  # noqa: BLE001 - an unreadable file warns about nothing
        return None
    if state.summary_phase in (Phase.IDLE, Phase.COMPLETE):
        return None
    return (
        f"the state file records phase {state.summary_phase.value}. If that is still "
        f"true on the exchange, deleting it leaves the bot unable to find those "
        f"positions on the next run. Close All Positions first."
    )


def _log_files() -> list[pathlib.Path]:
    """The log and its rollovers, newest first."""
    return sorted(pathlib.Path.cwd().glob(f"{LOG_FILE}*"))


def _erase_targets(
    config: Config, config_path: str
) -> list[tuple[str, str, list[pathlib.Path], str]]:
    from .config import PRIVATE_KEY_FILE
    from .state import dry_run_path

    return [
        ("1", "Trading state", [pathlib.Path(config.state_file),
                                pathlib.Path(dry_run_path(config.state_file))],
         "what the bot has open, and any recorded halt"),
        ("2", "Private key", [pathlib.Path(PRIVATE_KEY_FILE)],
         "wipes the key; the file stays, ready for a new one"),
        ("3", "Build caches", _cache_dirs(pathlib.Path.cwd()),
         "bytecode and lint caches -- these hold your username"),
        ("4", "Logs", _log_files(),
         "every run this machine has made, and your addresses"),
        ("5", "Settings", [pathlib.Path(config_path)],
         "resets sizes, leverage and targets to the shipped defaults"),
        ("6", "Proxy", [pathlib.Path(proxy.PROXY_FILE)],
         "wipes the proxy address; it usually carries a password"),
    ]


def _venv_note() -> list[str]:
    """What an erase cannot reach, and what to do about it.

    The bot runs from inside `app\\.venv`, and Windows will not let a running
    program delete its own executable -- a rmtree from in here fails with
    WinError 5 partway through and leaves a broken environment, which is worse
    than leaving it alone. So it is reported rather than attempted.
    """
    venv = pathlib.Path("app/.venv")
    if not venv.exists():
        return []
    return [
        "",
        f"  Not removable from here: {_shown(venv)}  ({_human_size(_size_of(venv))})",
        "    No settings live in it -- but your username does, in",
        "    pyvenv.cfg, the activate scripts and the pip shims. The bot is",
        "    running from inside it, so it cannot delete itself.",
        f"    To finish: close this window, delete the {venv_folder()} folder,",
        f"    then run {script('install')} to build a fresh one.",
    ]


def _erase_data(config: Config, config_path: str) -> None:
    """Delete what this machine has stored. Nothing here reaches the exchange."""
    from .config import PRIVATE_KEY_FILE

    state_file = pathlib.Path(config.state_file)
    key_file = pathlib.Path(PRIVATE_KEY_FILE)

    # _box does not wrap, so these lines are fitted to BOX_WIDTH by hand.
    # test_erase fails the screen if one of them grows past it.
    print("\n" + _box("ERASE LOCAL DATA", [
        "Deletes only what this computer stores.",
        "Your BULK account, positions and funds are",
        "untouched. Nothing reaches the exchange.",
    ]))

    entries = _erase_targets(config, config_path)
    print()
    for key, label, paths, note in entries:
        present = [p for p in paths if p.exists()]
        if not present:
            print(f"  {key}. {label:14}  nothing to delete")
            continue
        size = _human_size(sum(_size_of(p) for p in present))
        where = _shown(present[0]) if len(present) == 1 else f"{len(present)} items"
        print(f"  {key}. {label:14}  {where:34} {size:>10}")
        print(f"      {note}")
    print("  9. All of the above  -- back to a freshly installed copy")
    print("  0. back")
    for line in _venv_note():
        print(line)

    choice = _ask("\n  > ")
    if choice not in tuple(entry[0] for entry in entries) + ("9",):
        return

    wanted = entries if choice == "9" else [e for e in entries if e[0] == choice]
    targets = [p for _k, _l, paths, _n in wanted for p in paths if p.exists()]
    if not targets:
        print("\n  Nothing to delete.")
        _pause()
        return

    print("\n  About to erase:")
    for path in targets:
        print(f"    {_shown(path)}")

    if state_file in targets:
        warning = _live_cycle_warning(state_file)
        if warning:
            print(f"\n  !!  {warning}")

    if key_file in targets:
        # Not the usual confirmation. Losing the only copy of a signing key
        # loses the account itself -- from every tool, not just this one -- and
        # there is no amount of care afterwards that recovers it.
        print("\n  !!  THE PRIVATE KEY IS THE ONLY WAY TO SIGN FOR THIS ACCOUNT.")
        print("      Without another copy, you will not be able to trade or")
        print("      withdraw from it again -- from anywhere, not just here.")
        print("      Make sure it is written down somewhere else first.")
        print("\n      Type 'DELETE KEY' to confirm, anything else aborts.")
        if _ask("      > ") != "DELETE KEY":
            print("  aborted")
            _pause()
            return
    elif not _confirm(f"Erase {len(targets)} item(s) from this computer."):
        print("  aborted")
        _pause()
        return

    print()
    for path in targets:
        print(_delete(path, settings=pathlib.Path(config_path)))
    for line in _venv_note():
        print(line)
    _pause()


def _key_state(path: str) -> str:
    """How well the key file is actually protected, not merely whether it is.

    An empty password encrypts under a constant published in keystore.py, so
    the file opens for anyone holding this repository. Reporting that as
    "encrypted" tells an operator they are protected when they are not -- and
    the warning they saw is months behind them. It is detected the only way
    available: by opening the file with that constant.

    Costs one Argon2 derivation, so it is read once per visit rather than on
    every redraw of the menu.
    """
    from nacl.exceptions import CryptoError

    from . import keystore

    if not keystore.is_encrypted(path):
        return "PLAINTEXT"
    try:
        keystore.load(path, keystore.DEFAULT_PASSWORD)
    except keystore.KeystoreError as exc:
        # Only a failed decryption means "a password other than the default".
        # A file that is truncated, from a newer build, or unreadable also
        # fails to open -- and calling that "encrypted" told the operator
        # their key was safely protected when the bot could not read it at
        # all, which they would discover at the next start.
        if isinstance(exc.__cause__, CryptoError):
            return "encrypted"
        return "UNREADABLE"
    except Exception:  # noqa: BLE001 - any other failure is not "protected"
        return "UNREADABLE"
    return "default password"


def _accounts_menu(
    config: Config, config_path: str, settings: Settings | None = None
) -> None:
    from .config import PRIVATE_KEY_FILE

    state = _key_state(PRIVATE_KEY_FILE)
    # Counted from the file, not from the exchange: this line has to be right
    # before any account is read, and it is the answer to "I added a second
    # master -- did it take?" A screen that acts on every key should say how
    # many it found.
    keys = len(config.private_keys) or 1
    while True:
        print("\n" + _box("ACCOUNTS MANAGEMENT", [
            "1. Create New Subaccount",
            "2. Balance All Subaccounts",
            "3. Collect Funds to Main",
            f"4. Encrypt Private Key   [{state}]",
            "5. Erase Local Data",
            "6. Back",
        ]))
        print(f"  {keys} master key(s) in private_key.local")
        choice = _ask("\n  > ")
        if choice == "1":
            _create_subaccount(config)
        elif choice == "2":
            # Under the lock: moving margin takes it from under a run's positions.
            _locked("menu: balance", _balance_subaccounts)(config)
        elif choice == "3":
            _locked("menu: collect", _collect_to_master)(config)
        elif choice == "4":
            _encrypt_key(config)
            state = _key_state(PRIVATE_KEY_FILE)
        elif choice == "5":
            _erase_data(config, config_path)
            state = _key_state(PRIVATE_KEY_FILE)
            # The key may be gone: the next action reads the file again
            # rather than trading on a copy held from before the erase.
            if settings is not None:
                settings.forget_keys()
        elif choice in ("6", "0"):
            return


def _render_number(value: float) -> str:
    """YAML-safe decimal.

    Never scientific notation: YAML 1.1 does not reliably read `1e+06` as a
    number, and a target silently parsed as a string would disable the limit it
    was meant to set.
    """
    if value == int(value):
        return str(int(value))
    return f"{value:.8f}".rstrip("0").rstrip(".")


TARGET_BLOCK_COMMENT = (
    "# Execution target: whichever limit is reached first ends the run.\n"
    "# 0 disables a limit. burn_usd and volume_usd are measured from the\n"
    "# exchange's own fill records, so they survive a restart."
)


# -- writing the settings file ------------------------------------------------
#
# Every edit the menu makes goes through `_save_settings`, and every line it
# looks for is found by `_key_on`. There used to be four writers, each with its
# own idea of what a `key:` line looks like, and they disagreed in ways that
# mattered:
#
#   * `execution_target:  # note` was not recognised as the block, so the
#     target writer appended a second one. PyYAML keeps the LAST of two keys,
#     so every later edit landed in the first block and was thrown away -- the
#     menu said "set", and nothing changed.
#   * the market finder took the first `symbol:` anywhere in the file;
#   * each wrote the file in place with open(path, "w"): a crash or a full disk
#     mid-write left it truncated, and two of them wrote LF into a file that
#     Notepad had saved with CRLF.
#
# Line-walking rather than loading and dumping the YAML, still: the operator's
# comments are their notes, and a round trip through a YAML library deletes
# every one of them. What changed is that the result is now checked by the same
# loader the bot starts with before it replaces the file, so an edit that would
# leave the file unreadable -- or a file that already was -- is refused with the
# reason, and the file on disk is the one that was there before.

_KEY_LINE = re.compile(
    r"^(?P<indent>[ ]*)(?P<dash>-[ ]+)?(?P<key>[A-Za-z_][A-Za-z0-9_]*)[ ]*:(?=\s|$)(?P<rest>.*)$"
)


@dataclass(frozen=True)
class _KeyLine:
    """One `key: value` line, as far as the menu's edits need to know."""

    column: int  # where the key itself starts, past any `- `
    key: str
    dash: bool  # the line opens a list item
    prefix: str  # everything before the key: indentation and any `- `
    rest: str  # everything after the colon


def _key_on(line: str) -> _KeyLine | None:
    """The key a line sets, however it is spaced or commented, or None.

    `execution_target:`, `execution_target:   # note`, `  - symbol: BTC-USD`
    and `  cycles:   3  # groups` all read as the key they set. Comments,
    blank lines and continuation lines read as None.
    """
    match = _KEY_LINE.match(line)
    if match is None:
        return None
    prefix = match["indent"] + (match["dash"] or "")
    return _KeyLine(len(prefix), match["key"], bool(match["dash"]), prefix, match["rest"])


def _comment_of(rest: str) -> str:
    """The trailing comment of a value, with the spacing before it, or ''.

    YAML starts a comment at a `#` that follows whitespace; a `#` inside a
    value (`ETH#1`) is part of it. The values the menu writes are numbers and
    plain words, so quotes need no handling beyond that rule.
    """
    if rest.lstrip().startswith("#"):
        return "  " + rest.lstrip()
    match = re.search(r"\s#", rest)
    return "  " + rest[match.start():].lstrip() if match else ""


def _with_value(found: _KeyLine, value: str) -> str:
    """The same line with a new value, its trailing comment kept."""
    return f"{found.prefix}{found.key}: {value}{_comment_of(found.rest)}"


def _is_content(line: str) -> bool:
    """A line that is neither blank nor only a comment."""
    text = line.strip()
    return bool(text) and not text.startswith("#")


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _top_level(lines: list[str], key: str) -> int | None:
    """The line of top-level `key:`, or None. Refuses a file that has two."""
    found = [
        index for index, line in enumerate(lines)
        if (hit := _key_on(line)) is not None
        and hit.column == 0 and not hit.dash and hit.key == key
    ]
    if len(found) > 1:
        raise ConfigError(
            f"`{key}:` appears {len(found)} times in the settings file (lines "
            f"{', '.join(str(i + 1) for i in found)}). Only one can count: delete "
            "the others, then try again."
        )
    return found[0] if found else None


def _block_end(lines: list[str], header: int) -> int:
    """Where a top-level block ends: the next line that starts at column 0.

    Comments do not end it, wherever they sit -- a `# note` at the left margin
    between two markets is still between two markets.
    """
    for index in range(header + 1, len(lines)):
        if _is_content(lines[index]) and _indent(lines[index]) == 0:
            return index
    return len(lines)


def _end_of_block(lines: list[str], header: int) -> int:
    """Where to add to a top-level block, skipping the comments that trail it.

    The trailing comments belong to whatever comes NEXT -- they are the
    header of the following section -- so a market inserted after them would
    appear underneath somebody else's heading.
    """
    end = _block_end(lines, header)
    while end > header + 1 and not _is_content(lines[end - 1]):
        end -= 1
    return end


def _set_in_block(lines: list[str], header: int, key: str, value: str) -> list[str]:
    """Set `key` among the direct children of the block opened at `header`."""
    opened = _key_on(lines[header])
    if opened is not None and _is_content(opened.rest):
        raise ConfigError(
            f"`{opened.key}:` is written on one line. Write it as a block, one "
            "setting per line, to change it from the menu."
        )
    end = _block_end(lines, header)
    children = [i for i in range(header + 1, end) if _is_content(lines[i])]
    column = _indent(lines[children[0]]) if children else 2
    for index in children:
        found = _key_on(lines[index])
        if found is not None and found.column == column and found.key == key:
            lines[index] = _with_value(found, value)
            return lines
    lines.insert(header + 1, f"{' ' * column}{key}: {value}")
    return lines


def _save_settings(config_path: str, edit: Callable[[list[str]], list[str]]) -> None:
    """Apply one edit to the settings file, safely or not at all.

    The edited text goes to a temporary file beside the real one, is loaded by
    the same `load_config` the bot starts with, and only then replaces the
    file -- atomically, retried like the key store and the state file while Windows
    briefly has the destination locked. Line endings and a leading byte-order mark are
    kept as the file had them: Notepad saves CRLF, and a file that is half one
    and half the other is a file the next editor "fixes" in a diff of every
    line.
    """
    from .config import load_config

    path = pathlib.Path(config_path)
    data = path.read_bytes()
    bom = data.startswith(codecs.BOM_UTF8)
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ConfigError(
            f"{config_path} is not saved as UTF-8, so it cannot be edited safely "
            "from here. Open it in Notepad, choose File -> Save As, set Encoding "
            "to UTF-8, and save it again."
        ) from exc
    crlf = text.count("\r\n") * 2 >= text.count("\n") > 0
    lines = edit(text.splitlines())
    newline = "\r\n" if crlf else "\n"
    body = newline.join(lines).rstrip("\r\n") + newline

    handle, temp = tempfile.mkstemp(
        dir=str(path.parent) or ".", prefix=f".{path.name}.", suffix=".tmp"
    )
    try:
        with os.fdopen(handle, "wb") as out:
            out.write((codecs.BOM_UTF8 if bom else b"") + body.encode("utf-8"))
            out.flush()
            os.fsync(out.fileno())
        try:
            load_config(temp, require_credentials=False, warn=False)
        except ConfigError as exc:
            raise ConfigError(
                f"not saved -- {config_path} would not load afterwards: "
                f"{str(exc).replace(temp, config_path)}"
            ) from exc
        _replace_with_retry(temp, str(path))
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.remove(temp)


def _replace_with_retry(temp: str, path: str) -> None:
    """`os.replace`, retried while Windows has the destination locked.

    Notepad, OneDrive or a virus scanner holding settings.yaml for a moment
    turns the rename into a sharing violation that is gone milliseconds
    later. The key store and the state file retry the same way, on the one
    schedule they share, so there is one number to tune.
    """
    from .state import REPLACE_ATTEMPTS, REPLACE_RETRY_DELAY_S

    delay = REPLACE_RETRY_DELAY_S
    for attempt in range(1, REPLACE_ATTEMPTS + 1):
        try:
            os.replace(temp, path)
            return
        except PermissionError:
            if attempt == REPLACE_ATTEMPTS:
                raise
            time.sleep(delay)
            delay *= 2


def _write_target(config_path: str, key: str, value: float, defaults) -> None:
    """Set one key under `execution_target`, keeping the file's comments.

    Writes the whole block when the file predates execution targets.
    """
    def edit(lines: list[str]) -> list[str]:
        header = _top_level(lines, "execution_target")
        if header is not None:
            return _set_in_block(lines, header, key, _render_number(value))
        block = [TARGET_BLOCK_COMMENT, "execution_target:"]
        for name in ("cycles", "burn_usd", "volume_usd"):
            chosen = value if name == key else getattr(defaults, name)
            block.append(f"  {name}: {_render_number(chosen)}")
        return [*lines, "", *block]

    _save_settings(config_path, edit)


def _edit_target(config: Config, config_path: str, key: str, label: str) -> None:
    """Prompt for one execution-target value and persist it."""
    current = getattr(config.target, key)
    print(f"\n  current {label}: {_render_number(float(current))}  (0 disables it)")
    raw = _ask("  new value: ")
    if not raw:
        return
    try:
        value = tg_settings.number(raw)
        # `inf` and `nan` parse as floats. inf crashed `_render_number` on
        # the way to the file; nan passed `< 0` and would have been written
        # as a target that no progress ever reaches or exceeds.
        if not math.isfinite(value) or value < 0:
            raise ValueError
        if key == "cycles" and not value.is_integer():
            # Written as typed and read back as a whole number, so 2.5 would
            # save "2.5" and then refuse to load.
            raise ValueError
    except ValueError:
        print("  must be a non-negative number"
              + (" (a whole number of cycles)" if key == "cycles" else ""))
        return

    _write_target(config_path, key, value, config.target)
    setattr(config.target, key, int(value) if key == "cycles" else value)
    print(f"  {label} set to {_render_number(value)} in {config_path}")


def _write_scalar(config_path: str, key: str, value: str) -> None:
    """Set a top-level key, keeping the rest of the file as it is.

    Inserted above the markets block when absent rather than appended,
    because that is where the shipped file has it and where someone reading
    the file will look for it.
    """
    def edit(lines: list[str]) -> list[str]:
        at = _top_level(lines, key)
        if at is not None:
            found = _key_on(lines[at])
            lines[at] = _with_value(found, value)
            return lines
        anchor = _top_level(lines, "markets")
        if anchor is None:
            anchor = _top_level(lines, "legs")
        block = [f"{key}: {value}", ""]
        if anchor is None:
            return [*lines, "", *block]
        return [*lines[:anchor], *block, *lines[anchor:]]

    _save_settings(config_path, edit)


def _write_mode(config_path: str, mode: str) -> None:
    _write_scalar(config_path, "mode", mode)


def write_setting(config_path: str, key: str, value: str) -> None:
    """Set a top-level key in the settings file. For the Telegram menu,
    which changes the same settings as this one and must write them the
    same way."""
    _write_scalar(config_path, key, value)


def account_trees(config: Config) -> list[Tree]:
    """Every key's account tree, read from the exchange. See `_trees`."""
    return _trees(config)


_SYMBOL_LINE = re.compile(r"""^\s*(?:-\s+)?symbol\s*:\s*(['"]?)([^'"#\s]+)\1\s*(?:#.*)?$""")


def _symbol_on(line: str) -> str | None:
    """The market a `symbol:` line names, however it is spelled.

    Matched by exact text before, so `symbol: "ETH-USD"`, `symbol: ETH-USD  #
    the dear one` or `symbol:  ETH-USD` were all invisible -- and turning that
    market on or off from the menu failed with "not in the settings file" for a
    market the file plainly listed. Quotes, spacing and a trailing comment are
    what YAML itself ignores, so they are ignored here too.
    """
    match = _SYMBOL_LINE.match(line)
    return match.group(2) if match else None


def _market_item(lines: list[str], symbol: str) -> tuple[int, int, int] | None:
    """The market naming `symbol`: (first line, end, column of its fields).

    Looked for inside the `markets:` or `legs:` block only. It used to take the
    first `symbol:` anywhere in the file, which is a different setting the day
    any other block grows one.

    The item is found by its symbol line and widened to the whole entry: a
    `markets:` entry starts at its `- ` line, which need not be the symbol's
    (`- notional_usd: 100` then `symbol: ...` is the same market), and a
    `legs:` entry at its name. Starting at the symbol line instead missed an
    `enabled:` written above it, and the writer then added a second one.
    """
    for block in ("markets", "legs"):
        header = _top_level(lines, block)
        if header is None:
            continue
        end = _block_end(lines, header)
        for index in range(header + 1, end):
            if _symbol_on(lines[index]) != symbol:
                continue
            found = _key_on(lines[index])
            column = found.column if found is not None else _indent(lines[index])
            start = index
            if found is None or not found.dash:
                # Back to the line that opens this entry: the nearest one
                # above that sits further left than the fields do.
                for above in range(index - 1, header, -1):
                    if not _is_content(lines[above]):
                        continue
                    opener = _key_on(lines[above])
                    if opener is not None and opener.dash and opener.column == column:
                        start = above
                        break
                    if _indent(lines[above]) < column:
                        start = above
                        break
            stop = end
            for after in range(index + 1, end):
                if _is_content(lines[after]) and _indent(lines[after]) < column:
                    stop = after
                    break
            return start, stop, column
    return None


def _block_at(lines: list[str], symbol: str) -> tuple[int, int] | None:
    """The line range of the market naming `symbol`, or None."""
    found = _market_item(lines, symbol)
    return None if found is None else found[:2]


def _write_market_enabled(config_path: str, symbol: str, enabled: bool) -> None:
    """Turn one market on or off, leaving the rest of the file alone.

    Someone who turns ETH off for a week should find their notes about it
    when they turn it back on, which is why this edits one line rather than
    rewriting the file from what was loaded.
    """
    def edit(lines: list[str]) -> list[str]:
        found = _market_item(lines, symbol)
        if found is None:
            raise ConfigError(f"{symbol} is not in {config_path}")
        start, stop, column = found
        value = "true" if enabled else "false"
        for index in range(start, stop):
            hit = _key_on(lines[index])
            if hit is not None and hit.column == column and hit.key == "enabled":
                lines[index] = _with_value(hit, value)
                return lines
        # Right under the symbol, where the old writer put it and where
        # someone scanning for this market's switch will look.
        named = next(i for i in range(start, stop) if _symbol_on(lines[i]) == symbol)
        lines.insert(named + 1, f"{' ' * column}enabled: {value}")
        return lines

    _save_settings(config_path, edit)


def _append_market(
    config_path: str,
    symbol: str,
    template: LegConfig,
    *,
    notional: str | None = None,
    cap: str | None = None,
    leverage: float | None = None,
    enabled: bool = True,
) -> None:
    """Add a market to the file, copying its numbers from an existing one.

    Copied rather than asked for one field at a time: the numbers that matter
    are the size and the caps, and a market added with somebody's best guess
    at seven settings is a market that trades wrong. The copy is a starting
    point the operator can edit, and the screen says which market it came
    from.

    `notional`, `cap` and `leverage` are what `_add_market` worked out for the
    NEW market -- the template's dollar size (or a stand-in when it has none),
    and its leverage clamped to the new market's ceiling. Left as None they
    fall back to the template's own, for callers that have nothing to adjust.
    `enabled` is written in the same edit, so a market that must arrive
    switched off is never on the disk switched on.
    """
    if notional is None:
        notional = _render_span(template.notional_span, template.notional_usd)
    if cap is None and template.max_order_notional_usd > 0:
        cap = _render_span(template.max_order_span, template.max_order_notional_usd)
    if leverage is None:
        leverage = template.leverage

    fields = [
        f"notional_usd: {notional}",
        f"leverage: {_render_number(leverage)}" if leverage else None,
        f"offset_bps: {_render_span(template.offset_span, template.offset_bps)}",
        f"max_distance_bps: {_render_number(template.max_distance_bps)}",
        f"chase_patience_s: {_render_number(template.chase_patience_s)}",
        f"improve_ticks: {template.improve_ticks}",
        # Only when it is on: absent is off, and a new market should not grow
        # a line the template never had.
        f"join_depth_usd: {_render_number(template.join_depth_usd)}"
        if template.join_depth_usd > 0 else None,
        # Likewise: copied only when the market it is copied from changed it.
        f"time_in_force: {template.time_in_force}"
        if template.time_in_force != "ALO" else None,
        # Omitted rather than written as 0 when there is no dollar cap to copy:
        # absent means "the whole leg", which is what a coin cap copied into a
        # different coin could not honestly mean anyway.
        f"max_order_notional_usd: {cap}" if cap else None,
        f"enabled: {'true' if enabled else 'false'}",
    ]
    fields = [field for field in fields if field]

    def edit(lines: list[str]) -> list[str]:
        listed = _top_level(lines, "markets")
        mapped = _top_level(lines, "legs")
        if listed is None and mapped is None:
            raise ConfigError(f"{config_path} has neither a markets: nor a legs: block")
        if listed is not None:
            at = _end_of_block(lines, listed)
            block = [f"  - symbol: {symbol}"] + [f"    {field}" for field in fields]
        else:
            at = _end_of_block(lines, mapped)
            # A name of its own, because the mapping spelling needs one and the
            # two it shipped with are named after accounts that no longer pick
            # anything. The whole symbol, not the coin: `sol` was the spelling
            # this file used two versions ago, and naming a block that walked
            # straight into the check that refuses it.
            name = symbol.lower().replace("-", "_")
            # The symbol is a field here rather than part of the header: the
            # mapping spelling names a block and puts the market inside it.
            block = [f"  {name}:"] + [
                f"    {field}" for field in [f"symbol: {symbol}", *fields]
            ]
        lines[at:at] = [f"  # added from the menu, copied from {template.symbol}", *block]
        return lines

    _save_settings(config_path, edit)


def _render_span(span, fallback: float) -> str:
    """A size as the file spells it: `50-100` for a range, `100` otherwise."""
    if span is not None and span.low != span.high:
        return f"{_render_number(span.low)}-{_render_number(span.high)}"
    value = span.high if span is not None else fallback
    return _render_number(value)


def _market_line(leg: LegConfig) -> str:
    """One market, as the chooser shows it."""
    if leg.notional_usd > 0 or leg.notional_span is not None:
        size = f"${_render_span(leg.notional_span, leg.notional_usd)}"
    else:
        size = f"{_render_number(leg.size)} {leg.symbol.split('-')[0]}"
    state = "on " if leg.enabled else "off"
    return f"[{state}] {leg.symbol:<10} {size} per cycle"


def _exchange_markets(config: Config) -> dict[str, dict]:
    """Every market the exchange lists, keyed by symbol, from one request.

    One read serves the whole add screen -- the list to choose from, the new
    market's minimum order and its leverage ceiling -- where it used to be
    fetched twice, and the second copy could disagree with the first.
    """
    info = _http(config).get_exchange_info()
    markets = info if isinstance(info, list) else info.get("symbols", [])
    return {
        m["symbol"]: m for m in markets if isinstance(m, dict) and "symbol" in m
    }


# What a market added from the menu starts at when no existing market is sized
# in dollars to copy from. The shipped settings' own figure.
NEW_MARKET_NOTIONAL_USD = 100.0


def _template_market(config: Config) -> LegConfig | None:
    """The market a new one copies its size from: one written in dollars.

    Only a dollar size means the same thing in another market. `size: 0.001`
    is a quantity of BTC; copied into ETH-USD it would be a thousandth of an
    ether. And copying it as `notional_usd` -- which is what happened -- wrote
    `notional_usd: 0`, a market with no size, which the next load refused and
    took the whole bot down with it. Prefers one switched on, since that is the
    one somebody tuned recently.
    """
    in_dollars = [
        leg for leg in config.markets
        if leg.notional_usd > 0 or leg.notional_span is not None
    ]
    enabled = [leg for leg in in_dollars if leg.enabled]
    return (enabled or in_dollars or [None])[0]


def _add_market(config: Config, config_path: str) -> None:
    """Add one of the exchange's markets, copied from a market already set up."""
    have = {leg.symbol for leg in config.markets}
    try:
        listed = _exchange_markets(config)
    except Exception as exc:  # noqa: BLE001 - the menu must survive the exchange
        print(f"\n  could not read the market list: {exc}")
        return
    available = sorted(s for s in listed if s not in have)
    if not available:
        print("\n  every market the exchange lists is already in the file")
        return

    print()
    for index, symbol in enumerate(available, start=1):
        print(f"    {index}. {symbol}")
    answer = _ask("\n  which market? (0 aborts) > ")
    if not answer.isdigit() or not 1 <= int(answer) <= len(available):
        print("  aborted")
        return
    symbol = available[int(answer) - 1]
    for line in add_market(config, config_path, symbol, listed[symbol]):
        print(line)


def add_market(config: Config, config_path: str, symbol: str, spec: dict) -> list[str]:
    """Add `symbol` to the file, copied from a market already set up.

    Returns what to tell the operator, as the lines the terminal prints; the
    Telegram menu sends the same lines. `config.markets` is refreshed from the
    file afterwards.
    """
    notes: list[str] = []

    def read(key: str) -> float:
        try:
            return float(spec.get(key) or 0.0)
        except (TypeError, ValueError):
            return 0.0

    floor = read("minNotional")
    ceiling = read("maxLeverage")

    template = _template_market(config)
    switch_off = False
    if template is None:
        # Every market is sized in coins. The chase settings still copy fine;
        # the size cannot, so it starts at a stand-in and switched off.
        template = config.markets[0]
        start = max(floor, NEW_MARKET_NOTIONAL_USD)
        notional, cap = _render_number(start), None
        switch_off = True
        notes += [
            f"\n  !! {template.symbol} is sized in coins, which mean something else "
            f"in {symbol}.",
            f"     It will be added switched off at notional_usd: {notional}.",
            "     Set the size you want for it, then turn it on here.",
        ]
    else:
        notional, cap = None, None
        smallest = (
            template.notional_span.low
            if template.notional_span is not None
            else template.notional_usd
        )
        if floor and smallest and smallest < floor:
            # Said before it is written, not discovered as a rejected order an
            # hour into a run.
            switch_off = True
            notes += [
                f"\n  !! {symbol} will not accept an order under ${floor:g}, and the "
                f"size copied from {template.symbol} starts at ${smallest:g}.",
                "     It will be added switched off. Raise notional_usd for it,",
                "     then turn it on here.",
            ]

    leverage = template.leverage
    if leverage and ceiling and leverage > ceiling:
        # The run checks this at startup and refuses to start -- over a number
        # the menu itself wrote. Clamped here instead, and said.
        notes.append(
            f"\n  {template.symbol}'s leverage {_render_number(leverage)} is above "
            f"{symbol}'s maximum of {_render_number(ceiling)} -- using "
            f"{_render_number(ceiling)}."
        )
        leverage = ceiling

    _append_market(
        config_path, symbol, template,
        notional=notional, cap=cap, leverage=leverage, enabled=not switch_off,
    )
    notes.append(f"\n  {symbol} added to {config_path}, copied from {template.symbol}")
    # The menu reads the file again before every action, so the next Start
    # trades it. This screen's own list is refreshed here.
    from .config import load_config

    config.markets[:] = load_config(config_path, require_credentials=False, warn=False).markets
    notes.append("  The next Start trades it" + (" once it is switched on." if switch_off else "."))
    return notes


def exchange_markets(config: Config) -> dict[str, dict]:
    """Every market the exchange lists, keyed by symbol. See `_exchange_markets`."""
    return _exchange_markets(config)


def set_market_enabled(config_path: str, symbol: str, enabled: bool) -> None:
    """Turn one market on or off. See `_write_market_enabled`."""
    _write_market_enabled(config_path, symbol, enabled)


def write_market_setting(config_path: str, symbol: str, key: str, value: str) -> None:
    """Set one field of one market, keeping the rest of the file as it is.

    Found the way the on/off switch finds its line, in a `markets:` list or a
    `legs:` mapping; a field the market does not have yet is added right
    under its symbol.
    """
    def edit(lines: list[str]) -> list[str]:
        found = _market_item(lines, symbol)
        if found is None:
            raise ConfigError(f"{symbol} is not in {config_path}")
        start, stop, column = found
        for index in range(start, stop):
            hit = _key_on(lines[index])
            if hit is not None and hit.column == column and hit.key == key:
                lines[index] = _with_value(hit, value)
                return lines
        named = next(i for i in range(start, stop) if _symbol_on(lines[i]) == symbol)
        lines.insert(named + 1, f"{' ' * column}{key}: {value}")
        return lines

    _save_settings(config_path, edit)


def write_block_setting(config_path: str, block: str, key: str, value: str) -> None:
    """Set `key` under the top-level `block:`, adding the block when absent.

    A block added here holds only this key; everything else in it keeps its
    default, which is what an absent block meant already.
    """
    def edit(lines: list[str]) -> list[str]:
        header = _top_level(lines, block)
        if header is not None:
            return _set_in_block(lines, header, key, value)
        return [*lines, "", f"{block}:", f"  {key}: {value}"]

    _save_settings(config_path, edit)


def _markets_screen(config: Config, config_path: str) -> None:
    """Which markets trade. Every mode trades all of the ones switched on."""
    while True:
        print("\n  markets in the settings file:")
        for index, leg in enumerate(config.markets, start=1):
            print(f"    {index}. {_market_line(leg)}")
        live = [leg for leg in config.markets if leg.enabled]
        print(f"\n  {len(live)} of {len(config.markets)} switched on")
        print("\n  1-9  turn one on or off")
        print("  a    add a market")
        print("  0    back")

        answer = _ask("\n  > ").strip().lower()
        if answer in ("", "0"):
            return
        if answer == "a":
            _add_market(config, config_path)
            continue
        if not answer.isdigit() or not 1 <= int(answer) <= len(config.markets):
            print("  not one of the choices")
            continue

        leg = config.markets[int(answer) - 1]
        if leg.enabled and len(live) == 1:
            print("\n  that is the only market switched on -- there would be")
            print("  nothing left to trade. Turn another on first.")
            continue
        _write_market_enabled(config_path, leg.symbol, not leg.enabled)
        leg.enabled = not leg.enabled
        print(f"  {leg.symbol} is now {'on' if leg.enabled else 'off'}")


MODE_CHOICES = ("multi", "single", "delta-neutral", "auto-spread")

MODE_SUMMARY = {
    "multi": "every master and every sub, in one pool",
    "single": "one master and its own sub-accounts",
    "delta-neutral": "master + a random own sub, taker orders only",
    "auto-spread": "delta-neutral on the narrowest-spread market each cycle",
}


def _accounts_summary(config: Config) -> str:
    """One line saying which accounts the current mode puts in play."""
    keys = len(config.private_keys)
    if config.mode == "single":
        return f"single -- master {config.single_master} of {keys}"
    if config.mode == "delta-neutral":
        return f"delta-neutral -- each master with a random sub ({keys} key(s)), taker only"
    if config.mode == "auto-spread":
        kind = AUTO_SPREAD_LABELS[config.auto_spread.markets]
        return f"auto-spread {kind} -- narrowest spread each cycle ({keys} key(s)), taker only"
    return f"multi -- every master ({keys} key(s))"


def _pick_master(config: Config, config_path: str) -> bool:
    """Which master single mode trades. True when one was chosen."""
    try:
        trees = _trees(config)
    except NoAccountTree as exc:
        print(f"\n  {exc}")
        return False

    print("\n  which master?")
    for tree in trees:
        marker = "*" if tree.index == config.single_master else " "
        owned = f"{len(tree.subs)} sub-account(s)" if tree.subs else "no sub-accounts"
        print(f"  {marker} {tree.index}. {short_pubkey(tree.master)}  {owned}")
    answer = _ask("\n  > ")
    chosen = next((t for t in trees if answer == str(t.index)), None)
    if chosen is None:
        print("  aborted")
        return False
    if len(chosen.subs) < 1:
        # A group needs two accounts, and single mode has only this tree to
        # draw them from.
        print(f"\n  {short_pubkey(chosen.master)} owns no sub-accounts, so there")
        print("  is nothing for it to pair with. Create one first.")
        return False

    _write_scalar(config_path, "single_master", str(chosen.index))
    config.single_master = chosen.index
    return True


def _pick_auto_kind(config: Config, config_path: str) -> bool:
    """Which markets auto-spread picks from. True when one was chosen."""
    print("\n  auto-spread: which markets may it pick from?")
    for index, kind in enumerate(AUTO_SPREAD_KINDS, start=1):
        marker = "*" if kind == config.auto_spread.markets else " "
        print(f"  {marker} {index}. {AUTO_SPREAD_LABELS[kind]}")
    answer = _ask("\n  > ")
    if not answer.isdigit() or not 1 <= int(answer) <= len(AUTO_SPREAD_KINDS):
        print("  aborted")
        return False
    kind = AUTO_SPREAD_KINDS[int(answer) - 1]
    write_block_setting(config_path, "auto_spread", "markets", kind)
    config.auto_spread.markets = kind
    return True


# A ticker switched off is written as a comment, so the file still shows it:
# `#   - SPACEX`. Read back the same way, to be rewritten rather than doubled.
_TICKER_ITEM = re.compile(r"^(?P<indent>[ ]*)-[ ]+(?P<ticker>[^\s#]+)")
_TICKER_OFF = re.compile(r"^[ ]*#[ ]*-[ ]+(?P<ticker>[^\s#]+)")


def write_ticker_list(
    config_path: str, kind: str, on: list[str] | None, off: list[str] | tuple[str, ...] = (),
) -> None:
    """Write `auto_spread.<kind>:` as the tickers `on`, and `off` commented out.

    `on` None takes the list out, which means every listed market of that
    kind. The rest of the file, `auto_spread:`'s other keys included, stays as
    it was.
    """
    def item_lines(column: int) -> list[str]:
        if on is None:
            return []
        pad = " " * column
        return [
            f"{pad}{kind}:",
            *(f"{pad}  - {ticker}" for ticker in on),
            *(f"#{' ' * (column + 1)}- {ticker}" for ticker in off),
        ]

    def edit(lines: list[str]) -> list[str]:
        header = _top_level(lines, "auto_spread")
        if header is None:
            return [*lines, "", "auto_spread:", *item_lines(2)] if on is not None else lines
        opened = _key_on(lines[header])
        if opened is not None and _is_content(opened.rest):
            raise ConfigError(
                "`auto_spread:` is written on one line. Write it as a block, one "
                "setting per line, to change it from the menu."
            )
        end = _block_end(lines, header)
        children = [i for i in range(header + 1, end) if _is_content(lines[i])]
        column = _indent(lines[children[0]]) if children else 2
        start = next(
            (i for i in children
             if (hit := _key_on(lines[i])) is not None
             and hit.column == column and not hit.dash and hit.key == kind),
            None,
        )
        if start is None:
            where = _end_of_block(lines, header)
            return [*lines[:where], *item_lines(column), *lines[where:]]
        stop = start + 1
        while stop < end and (
            ((item := _TICKER_ITEM.match(lines[stop])) and len(item["indent"]) >= column)
            or _TICKER_OFF.match(lines[stop])
        ):
            stop += 1
        return [*lines[:start], *item_lines(column), *lines[stop:]]

    _save_settings(config_path, edit)


def _ticker_universe(config: Config, kind: str) -> list[str]:
    """Every ticker of `kind` to offer: what the exchange lists, and the list's own.

    Without the exchange, the shipped file's list stands in for it.
    """
    try:
        listed = _exchange_markets(config)
    except Exception as exc:
        print(f"  could not ask the exchange which markets it lists ({describe(exc)})")
        print("  showing the tickers in the settings and the shipped list")
        written = autospread.written_of(config.auto_spread, kind)
        return sorted(dict.fromkeys([*shipped_tickers(kind), *written]))
    return autospread.ticker_universe(listed, config.auto_spread, kind)


def _shipped_settings() -> pathlib.Path:
    return pathlib.Path(__file__).resolve().parents[1] / "settings.default.yaml"


def shipped_tickers(kind: str) -> tuple[str, ...]:
    """The shipped settings' auto-spread list of `kind`: BULK's markets of the day."""
    shipped = load_config(str(_shipped_settings()), require_credentials=False, warn=False)
    return tuple(getattr(shipped.auto_spread, kind) or ())


def _ticker_summary(config: Config, kind: str) -> str:
    tickers = getattr(config.auto_spread, kind)
    if tickers is None:
        return "every listed"
    return f"{len(tickers)} ticker(s)" if tickers else "none"


def _auto_tickers_screen(config: Config, config_path: str) -> None:
    """Which tickers auto-spread may pick from: `auto_spread.tradfi` / `.crypto`."""
    kinds = ("tradfi", "crypto")
    while True:
        print(f"\n  auto-spread picks from: {AUTO_SPREAD_LABELS[config.auto_spread.markets]}")
        for index, kind in enumerate(kinds, start=1):
            print(f"    {index}. {AUTO_SPREAD_LABELS[kind]:<7} [{_ticker_summary(config, kind)}]")
        print("    0. back")
        answer = _ask("\n  > ").strip()
        if answer in ("", "0"):
            return
        if answer in ("1", "2"):
            _ticker_list_screen(config, config_path, kinds[int(answer) - 1])
        else:
            print("  not one of the choices")


def _ticker_list_screen(config: Config, config_path: str, kind: str) -> None:
    """Switch one kind's tickers on and off; add one the exchange lists later."""
    label = AUTO_SPREAD_LABELS[kind]
    universe = _ticker_universe(config, kind)
    while True:
        written = getattr(config.auto_spread, kind)
        on = autospread.tickers_on(universe, written)
        print(f"\n  {label} tickers (on = auto-spread may pick it):")
        for index, ticker in enumerate(universe, start=1):
            print(f"    {index:>2}. [{'on ' if ticker in on else 'off'}] {ticker}")
        if written is None:
            print("\n  no list in the file: every listed market, new listings included")
        print("\n  1-N  switch one     a  all on     n  add a ticker")
        print("  x    no list: every listed market, new ones too     0  back")
        answer = _ask("\n  > ").strip().lower()
        if answer in ("", "0"):
            return
        if answer == "x":
            new_on = None
        elif answer == "a":
            new_on = list(universe)
        elif answer == "n":
            typed = _ask("  ticker, like AAPL: ").strip().upper()
            ticker = autospread.base_of(typed) if typed else ""
            if not re.fullmatch(r"[A-Z0-9]+", ticker):
                print("  not a ticker")
                continue
            if ticker not in universe:
                universe = sorted([*universe, ticker])
            new_on = sorted(dict.fromkeys([*on, ticker]))
        elif answer.isdigit() and 1 <= int(answer) <= len(universe):
            ticker = universe[int(answer) - 1]
            if ticker in on and len(on) == 1:
                print(f"\n  {ticker} is the last {label} ticker switched on. To leave")
                print(f"  {label} out, pick the other kind in Configuration -> Mode.")
                continue
            new_on = [t for t in on if t != ticker] if ticker in on else [*on, ticker]
            new_on = [t for t in universe if t in new_on]
        else:
            print("  not one of the choices")
            continue
        off = [] if new_on is None else [t for t in universe if t not in new_on]
        try:
            write_ticker_list(config_path, kind, new_on, off)
        except ConfigError as exc:
            print(f"  not saved: {exc}")
            continue
        setattr(config.auto_spread, kind, None if new_on is None else tuple(new_on))
        print("  saved -- used from the next Start")


def _accounts_screen(config: Config, config_path: str) -> None:
    """Which accounts trade together -- one master's, or everyone's.

    The difference is what the exchange can see. A trade between two accounts
    under one master is a self-trade to it, and its own fee documentation
    excludes those from qualifying volume. A trade between accounts under two
    different masters is not a self-trade to anyone, because nothing on the
    exchange links one master to another.
    """
    print(f"\n  now: {_accounts_summary(config)}")
    for index, mode in enumerate(MODE_CHOICES, start=1):
        marker = "*" if mode == config.mode else " "
        print(f"  {marker} {index}. {mode:<13} {MODE_SUMMARY[mode]}")
    print("    0. back")

    answer = _ask("\n  > ")
    if answer in ("", "0"):
        return
    if not answer.isdigit() or not 1 <= int(answer) <= len(MODE_CHOICES):
        print("  not one of the choices")
        return

    chosen = MODE_CHOICES[int(answer) - 1]
    if not config.private_keys:
        print("\n  no keys in private_key.local -- nothing can trade yet")
        return
    if chosen == "single" and not _pick_master(config, config_path):
        return
    if chosen == "auto-spread" and not _pick_auto_kind(config, config_path):
        return
    if chosen != config.mode:
        _write_mode(config_path, chosen)
        config.mode = chosen
    print(f"  accounts: {_accounts_summary(config)}")


def _markets(config: Config, config_path: str) -> None:
    """Markets and accounts: what is traded, and by whom.

    One screen because they are the two halves of the same question and used
    to be one setting. They were separated when it became clear they had
    never been the same thing: how many markets are open says nothing about
    which accounts are on either side of a trade.
    """
    while True:
        traded = ", ".join(leg.symbol for leg in config.active_legs) or "none"
        tickers = ", ".join(
            f"{AUTO_SPREAD_LABELS[kind]} {_ticker_summary(config, kind)}"
            for kind in ("tradfi", "crypto")
        )
        print("\n" + _box("MARKETS & ACCOUNTS", [
            f"1. Mode       [{_accounts_summary(config)}]",
            f"2. Markets    [{traded}]",
            "3. Auto-spread tickers",
            f"     {tickers}",
            "0. Back",
        ]))
        print(f"  up to {config.max_groups} group(s) at once, "
              f"{config.max_takers} account(s) per hedge")
        choice = _ask("\n  > ")
        if choice == "1":
            _accounts_screen(config, config_path)
        elif choice == "2":
            _markets_screen(config, config_path)
        elif choice == "3":
            _auto_tickers_screen(config, config_path)
        elif choice in ("0", ""):
            return


def _print_run(
    title: str, http, trees, config: Config,
    started: float, ended: float | None, *, with_targets: bool, saved: dict | None = None,
) -> None:
    """One run's spend, split the way the run screen splits it.

    Fees and spread/slippage apart, because only one of the two is ours to
    change. The spread is what the trades lost on price, fees excluded; the
    run ends flat, so it is the cash the trades moved, and a leftover
    position (an unfinished run) is valued at the market.
    """
    import datetime

    from .fees import RunTotals, burned_usd

    # From what the run itself counted, with whatever was traded since: the
    # exchange may have forgotten its first fills.
    run = RunTotals(started * 1000, saved).update(
        http, [tree.accounts for tree in trees], until_ms=ended * 1000 if ended else None,
    )
    prices = {}
    for symbol, base in run.base_by_symbol.items():
        if abs(base) > 1e-12:
            try:
                ticker = http.get_ticker(symbol)
                prices[symbol] = float(ticker.get("markPrice") or ticker.get("lastPrice") or 0.0)
            except Exception:  # noqa: BLE001 - shown as unknown below
                prices[symbol] = 0.0
    priced = all(prices.get(symbol) for symbol, base in run.base_by_symbol.items() if abs(base) > 1e-12)
    burned = burned_usd(run.fees_usd)
    spread = -run.price_result_usd(prices) if priced else None
    volume = run.volume_usd

    def when(ts: float) -> str:
        return datetime.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")

    span = f"{when(started)} -> {when(ended)}" if ended else f"since {when(started)}"
    minutes = ((ended or datetime.datetime.now().timestamp()) - started) / 60
    print(f"\n  {title}")
    print(f"    {span}  ({minutes:,.0f} min, {run.fills} fills)")
    print(f"    fees          ${burned:,.2f}")
    if spread is None:
        print("    spread/slip   unknown -- no price for the position still open")
    else:
        print(f"    spread/slip   ${spread:,.2f}")
        print(f"    total cost    ${burned + spread:,.2f}")
    print(f"    volume        ${volume:,.2f}  (all fills)")
    print(f"    self-trades   ${run.self_trade_volume_usd:,.2f}  (between your own accounts)")
    if volume > 0 and spread is not None:
        per = 100_000 / volume
        print(
            f"    per $100k     fees ${burned * per:,.2f} + spread ${spread * per:,.2f}"
            f" = ${(burned + spread) * per:,.2f}"
        )
    if with_targets:
        if config.target.burn_usd > 0:
            print(f"    burn target   ${burned:,.4f} of ${config.target.burn_usd:,.2f}")
        if config.target.volume_usd > 0:
            print(f"    volume target ${run.qualifying_volume_usd:,.2f} of ${config.target.volume_usd:,.2f}")


def _target_progress(config: Config) -> None:
    """Realised spend and volume, for this run and for the account's lifetime.

    Both, because they answer different questions and showing only the lifetime
    figure is what made a finished target look permanent.
    """
    from .fees import account_fee_tier, burned_usd, fee_state, realised_for_trees
    from .weekly import lifetime_fees
    from .state import StateStore

    trees = _trees(config)
    http = _http(config)
    totals = realised_for_trees(http, [tree.accounts for tree in trees])
    state = StateStore(config.state_file).load()

    read = burned_usd(totals.fees_usd)
    try:
        burned = lifetime_fees(config.http_url, [user for tree in trees for user in tree.accounts])
    except Exception as exc:  # noqa: BLE001 - the rest of the screen still stands
        log.warning("lifetime fees could not be read: %s", describe(exc))
        burned = read

    print(f"\n  fills {totals.fills}")
    print("\n  ALL TIME")
    print(f"    burned        ${burned:,.4f}")
    if burned - read > 0.01:
        # The fills are what volume is counted from, and only the latest few
        # thousand of each account come back. The fees are its own total.
        print(f"    below: only the latest trades, which paid ${read:,.2f} of it --")
        print("    the exchange no longer returns the earlier ones")
    print(f"    volume        ${totals.volume_usd:,.2f}")
    print(f"    self-trades   ${totals.self_trade_volume_usd:,.2f}  (between your own accounts)")
    print(f"    qualifying    ${totals.qualifying_volume_usd:,.2f}  (referral window)")
    print(f"    fee tier      ${totals.tier_volume_usd:,.2f}  (docs say self-trades do not count)")

    # An unfinished run first: its counts are still live, and the next start
    # resumes it. Then the last run that ended -- which is what the operator
    # opens this screen to see, and what used to read "not started" the moment
    # a run finished, because its counts had just been cleared.
    if state.has_baseline:
        _print_run(
            "CURRENT RUN  (unfinished -- the next start resumes it)",
            http, trees, config, state.baseline_at, None, with_targets=True, saved=state.run_totals,
        )
    if state.last_run_started_at > 0.0:
        _print_run(
            "LAST RUN", http, trees, config,
            state.last_run_started_at, state.last_run_ended_at, with_targets=False,
            saved=state.last_run_totals,
        )
    elif not state.has_baseline:
        print("\n  LAST RUN\n    none recorded yet -- shown after the next run ends")

    # One line per master. The tier is a fact about a master account, so
    # with several keys there is no single "the" tier to print -- and the
    # cheapest of them tells the operator nothing about what the others pay.
    alone = len(trees) == 1
    print()
    quoted = False
    for tree in trees:
        quote = account_fee_tier(config.http_url, tree.master)
        if not quote:
            continue
        quoted = True
        print(
            f"  {tree.title(alone)} tier {quote.tier_index} in the "
            f"{quote.window_days}-day window: "
            f"maker {quote.maker_bps} bps, taker {quote.taker_bps} bps"
        )
    if not quoted:
        schedule = fee_state(config.http_url).get("global")
        if schedule:
            tier = schedule.tier_for(0.0)
            print(
                f"  no tier quote yet; the {schedule.window_days}-day schedule starts at "
                f"maker {tier.maker_bps} bps, taker {tier.taker_bps} bps"
            )
    _pause()


# -- what Telegram's menu changes, from the terminal ------------------------------
#
# The same settings, read and written the same way: tg_settings says where each
# one lives and how a typed value is read, and the writers above load the edited
# file before it replaces the real one -- so a value the bot would refuse is
# refused here too, with the reason, and the file stays as it was.


def _reread(config: Config, config_path: str) -> None:
    """Bring `config` up to date with the file, keys and a --mode left alone."""
    fresh = load_config(
        config_path, require_credentials=False, private_keys=list(config.private_keys),
        warn=False,
    )
    for name in vars(fresh):
        if name not in ("private_keys", "private_key", "mode"):
            setattr(config, name, getattr(fresh, name))


def _plain(title: str) -> str:
    """A Telegram section title without its emoji: not every console draws them."""
    head, _, rest = title.partition(" ")
    return rest if rest and not head.isascii() else title


def _ask_setting(config: Config, config_path: str, setting, symbol: str | None = None) -> None:
    """Ask for one setting's new value, write it, and say what changed."""
    leg = next((m for m in config.markets if m.symbol == symbol), None) if symbol else None
    before = tg_settings.shown(setting.read(leg if symbol else config))
    title = f"{symbol} -- {setting.label}" if symbol else setting.label
    print(f"\n  {title}: {before}")
    print(f"  {setting.help}")
    raw = _ask(f"  new value ({tg_settings.example(setting)}; Enter keeps it): ")
    if not raw:
        return
    try:
        value = tg_settings.parse(setting, raw)
    except ValueError as exc:
        print(f"  {exc} -- nothing changed")
        return
    try:
        if setting.block == tg_settings.MARKET:
            write_market_setting(config_path, symbol, setting.key, value)
        elif setting.block == tg_settings.TOP:
            _write_scalar(config_path, setting.key, value)
        else:
            write_block_setting(config_path, setting.block, setting.key, value)
    except ConfigError as exc:
        print(f"  refused: {exc}")
        print("  nothing changed")
        return
    _reread(config, config_path)
    where = f"{symbol} " if symbol else ""
    print(f"  {where}{setting.label}: {before} -> {value}  (saved, used from the next Start)")


def _settings_list(config: Config, config_path: str, title: str, settings, symbol=None) -> None:
    """A numbered list of settings; pick one to change it."""
    while True:
        target = next((m for m in config.markets if m.symbol == symbol), None) if symbol else config
        if target is None:
            print(f"\n  {symbol} is no longer in the settings file")
            return
        print(f"\n  {title}")
        for index, setting in enumerate(settings, start=1):
            value = tg_settings.shown(setting.read(target))
            print(f"    {index}. {setting.label:<28} [{value}]")
            print(f"         {setting.help}")
        print("    0. back")
        answer = _ask("\n  > ")
        if answer in ("", "0"):
            return
        if not answer.isdigit() or not 1 <= int(answer) <= len(settings):
            print("  not one of the choices")
            continue
        _ask_setting(config, config_path, settings[int(answer) - 1], symbol)


def _market_settings(config: Config, config_path: str) -> None:
    """Size, max order, leverage and maker settings, one market at a time."""
    while True:
        print("\n  which market?")
        for index, leg in enumerate(config.markets, start=1):
            size = tg_settings.shown(tg_settings.MARKET_SETTINGS[0].read(leg))
            print(f"    {index}. {leg.symbol:<12} ${size:<12} {'on' if leg.enabled else 'off'}")
        print("    0. back   (switch markets on or off, or add one: Markets & Accounts -> Markets)")
        answer = _ask("\n  > ")
        if answer in ("", "0"):
            return
        if not answer.isdigit() or not 1 <= int(answer) <= len(config.markets):
            print("  not one of the choices")
            continue
        leg = config.markets[int(answer) - 1]
        if leg.size and not leg.notional_usd and leg.notional_span is None:
            print(f"\n  {leg.symbol} is sized in coins (size {tg_settings.render(leg.size)}). Delete")
            print("  `size:` in the file to size it in dollars here.")
        _settings_list(config, config_path, leg.symbol, tg_settings.MARKET_SETTINGS, leg.symbol)


def _settings_screen(config: Config, config_path: str) -> None:
    """Everything Telegram's Settings button changes, in the same sections.

    Only the sections and settings the current mode uses, as in Telegram.
    """
    while True:
        sections = tg_settings.visible(config.mode)
        lines = ["1. Per-market sizes"]
        lines += [f"{i}. {_plain(title)}" for i, (_k, title, _s) in enumerate(sections, start=2)]
        print("\n" + _box("SETTINGS", [*lines, "0. Back"]))
        for line in tg_settings.summary(config):
            print(f"  {line}")
        print("  saved to settings.yaml, used from the next Start")
        answer = _ask("\n  > ")
        if answer in ("", "0"):
            return
        if answer == "1":
            _market_settings(config, config_path)
        elif answer.isdigit() and 2 <= int(answer) <= len(sections) + 1:
            _key, title, settings = sections[int(answer) - 2]
            _settings_list(config, config_path, _plain(title), settings)
        else:
            print("  not one of the choices")


def _mode_line(config: Config) -> str:
    if config.mode == "single":
        return f"single, master {config.single_master}"
    if config.mode == "auto-spread":
        return f"auto-spread {AUTO_SPREAD_LABELS[config.auto_spread.markets]}"
    return config.mode


def _excluded_summary(config: Config) -> str:
    off = len(config.excluded_accounts)
    return f"{off} switched off" if off else "all on"


def _accounts_on_off(config: Config, config_path: str) -> None:
    """Switch accounts on or off for the next Start: `excluded_accounts`."""
    trees = _trees(config)
    while True:
        excluded = list(config.excluded_accounts)
        listed: list[str] = []
        print("\n  accounts (off = never drawn into a new cycle; Close All still closes it):")
        for tree in trees:
            for number, pubkey in enumerate(tree.accounts):
                listed.append(pubkey)
                name = f"M{tree.index}" if number == 0 else f"S{tree.index}.{number}"
                state = "off" if pubkey in excluded else "on "
                print(f"    {len(listed):>2}. [{state}] {name:<6} {short_pubkey(pubkey)}")
        if config.mode in ("delta-neutral", "auto-spread"):
            print(f"\n  {config.mode} pairs a master with its own subs: a master")
            print("  switched off takes its subs out too.")
        print("\n  1-N  switch one     a  switch all on     0  back")
        answer = _ask("\n  > ").strip().lower()
        if answer in ("", "0"):
            return
        if answer == "a":
            excluded = []
        elif answer.isdigit() and 1 <= int(answer) <= len(listed):
            pubkey = listed[int(answer) - 1]
            if pubkey in excluded:
                excluded.remove(pubkey)
            else:
                excluded.append(pubkey)
        else:
            print("  not one of the choices")
            continue
        _write_scalar(config_path, "excluded_accounts",
                      "[" + ", ".join(f'"{pubkey}"' for pubkey in excluded) + "]")
        config.excluded_accounts = tuple(excluded)
        print(f"  saved: {_excluded_summary(config)}")


def _weekly_report(config: Config) -> None:
    """Spend and AURA for one AURA week (Sat 13:00 UTC to Sat 13:00 UTC)."""
    import datetime as dt

    from . import weekly

    latest = weekly.last_finished_week(dt.datetime.now(dt.timezone.utc))
    start, end = weekly.week_window(latest)
    print(f"\n  last finished AURA week: {latest}  ({start:%b %d %H:%M} -> {end:%b %d %H:%M} UTC)")
    print("  earlier weeks:")
    for number in range(latest - 1, max(0, latest - 8), -1):
        week_start, week_end = weekly.week_window(number)
        print(f"    {number:>3}  {week_start:%b %d} -> {week_end:%b %d}")
    print("  (the automatic Saturday report is a switch in Telegram -> Weekly report)")
    answer = _ask(f"  week number (Enter = {latest}, a = average over all weeks, 0 = back): ").strip()
    if answer == "0":
        return
    if answer.lower() == "a":
        print(f"  reading every account's history since {weekly.week_window(1)[0]:%b %d} "
              "-- this takes a few minutes...")
        trees = _trees(config)
        summary = weekly.build_summary(
            config.http_url, [list(t.accounts) for t in trees], list(range(1, latest + 1)),
            saved_in=weekly.totals_path(config),
        )
        print("\n  Average cost, all weeks")
        for line in weekly.render_summary(summary):
            print(f"  {line}")
        _pause()
        return
    if answer and (not answer.isdigit() or not 1 <= int(answer) <= latest):
        print(f"  week {answer} has not ended yet -- the last finished one is {latest}")
        _pause()
        return
    week = int(answer) if answer else latest
    print("  reading every account's history -- this takes up to a minute...")
    trees = _trees(config)
    report = weekly.build_report(config.http_url, [list(t.accounts) for t in trees], week,
                                 saved_in=weekly.totals_path(config))
    names = {tree.accounts[0]: f"M{tree.index}" for tree in trees}
    print(f"\n  Week {week}")
    for line in weekly.render(report, names):
        print(f"  {line}")
    _pause()



def _configuration(config: Config, config_path: str) -> None:
    while True:
        target = config.target
        print("\n" + _box("CONFIGURATION", [
            "Execution Target:",
            "  whichever is reached first; 0 disables",
            "",
            f"1. Number of Cycles      [{target.cycles or 'unlimited'}]",
            f"2. Total Amount to Burn  [${target.burn_usd:,.2f}]",
            f"3. Total Trading Volume  [${target.volume_usd:,.2f}]",
            "",
            f"4. Markets & Accounts    [{config.mode}]",
            f"     {', '.join(leg.symbol for leg in config.active_legs)}",
            "5. Progress",
            "",
            f"6. Mode                  [{_mode_line(config)}]",
            f"7. Accounts on/off       [{_excluded_summary(config)}]",
            "8. Settings              sizes, hold, groups, risk,",
            "                          taking, auto-spread, pause",
            "9. Weekly report         spend and AURA for a week",
            "0. Back",
        ]))
        choice = _ask("\n  > ")
        if choice == "1":
            _edit_target(config, config_path, "cycles", "cycle count")
        elif choice == "2":
            _edit_target(config, config_path, "burn_usd", "burn target (USD of fees)")
        elif choice == "3":
            _edit_target(config, config_path, "volume_usd", "volume target (USD, qualifying)")
        elif choice == "4":
            _markets(config, config_path)
        elif choice == "5":
            _target_progress(config)
        elif choice == "6":
            _accounts_screen(config, config_path)
        elif choice == "7":
            _accounts_on_off(config, config_path)
        elif choice == "8":
            _settings_screen(config, config_path)
        elif choice == "9":
            _weekly_report(config)
        elif choice in ("0", ""):
            return


LIMIT_CLOSE_TIMEOUT_S = 300.0
BOOK_CLOSE_TIMEOUT_S = 900.0


def _close_all(config: Config) -> None:
    """Close everything: at market, with resting limit orders, or by the book.

    Both are reduce-only, so neither can open a position. The difference is what
    they cost and what they promise:

      market  pays the spread and a taker fee on every unit, and is done in
              seconds. Use it when being flat matters more than the price.
      limit   rests at the front of the book and pays neither, but it waits on
              someone else to trade with it, and can run out of time.
    """
    print("\n  Cancels every order and closes all strategy positions.")
    print("  Reduce-only throughout, so it can never open a position.")
    print("\n  1. dry run       -- show what would be sent, submit nothing")
    print("  2. market close  -- REAL FUNDS, immediate, pays the spread")
    print("  3. limit close   -- REAL FUNDS, rests at the best price, no taker")
    print(f"                      fee. Gives up after "
          f"{LIMIT_CLOSE_TIMEOUT_S / 60:g} minutes if it cannot fill.")
    print("  4. close by book -- REAL FUNDS, like a delta-neutral exit: waits for")
    print("                      the spread, IOC slices sized to the book, each")
    print(f"                      hedged at once. Gives up after "
          f"{BOOK_CLOSE_TIMEOUT_S / 60:g} minutes.")
    print("  0. back")

    choice = _ask("\n  > ")
    if choice == "1":
        asyncio.run(cmd_flatten(config, dry_run=True))
    elif choice == "2":
        if _confirm("Close all positions at market."):
            asyncio.run(cmd_flatten(config, dry_run=False))
        else:
            print("  aborted")
    elif choice == "3":
        if _confirm(
            f"Close all positions with resting limit orders, giving up after "
            f"{LIMIT_CLOSE_TIMEOUT_S / 60:g} minutes."
        ):
            print("\n  Resting at the front of the book. This waits on the market,")
            print("  so it can take a while -- Ctrl+C cancels the orders and stops.")
            asyncio.run(
                cmd_flatten(
                    config, dry_run=False, limit=True,
                    timeout_s=LIMIT_CLOSE_TIMEOUT_S,
                )
            )
        else:
            print("  aborted")
    elif choice == "4":
        if _confirm(
            f"Close all positions by the book, giving up after "
            f"{BOOK_CLOSE_TIMEOUT_S / 60:g} minutes."
        ):
            print("\n  Waiting for spreads inside taking.max_spread_bps. This can take")
            print("  a while -- Ctrl+C stops it; whatever is left stays open.")
            asyncio.run(
                cmd_flatten(
                    config, dry_run=False, by_book=True,
                    timeout_s=BOOK_CLOSE_TIMEOUT_S,
                )
            )
        else:
            print("  aborted")
    _pause()


# -- entry point ------------------------------------------------------------


# The main menu, in order. Numbered from this list rather than by hand, and the
# one place anything else learns an item's number from -- the stop banner a
# live run prints names "Close All Positions" by its number, and that number
# was a literal in cli.py waiting for the day this list changed.
CLOSE_ALL_LABEL = "Close All Positions"
MAIN_ITEMS = (
    "Start",
    "Active Strategy",
    "History",
    "Accounts Management",
    "Configuration",
    CLOSE_ALL_LABEL,
    "Logs",
    "Telegram Control",
)


def main_item(label: str) -> str:
    """`label` as the main menu shows it, number included: `6. Close ...`."""
    return f"{MAIN_ITEMS.index(label) + 1}. {label}"


class Settings:
    """settings.yaml, read again for every action, and the keys read once.

    The menu used to read the file once, when it opened, and hand that one
    Config to everything for the rest of its life. An edit made in Notepad
    while it was open did nothing until a restart -- the add-market screen had
    to say "exit and run again" -- and a run's sizes, written into that one
    Config, became the next run's unless every caller remembered to copy it
    first. Now every action gets the file as it is at that moment.

    The keys are the exception. Reading them can mean typing a password, and
    asking for it before every action would be a reason to stop encrypting the
    key file. They are read once and kept until the key file is erased.
    `forget_keys` drops them.

    `on_load` runs after every successful read: the CLI applies the log level
    and the request pacing there, from whatever the file now says.
    """

    def __init__(
        self,
        path: str,
        *,
        mode: str | None = None,
        on_load: Callable[[Config], None] | None = None,
    ):
        self.path = path
        self.mode = mode
        self.on_load = on_load
        self.keys: list[str] | None = None
        self._proxy_version: object = None

    def load(self) -> Config:
        """The settings as they are now. Raises ConfigError or ProxyError."""
        from .config import load_config, load_private_keys

        self._apply_proxy()
        if self.keys is None:
            # The file first: a typo in it should be found before anyone is
            # asked for a password it was never going to get past.
            load_config(self.path, require_credentials=False, mode=self.mode)
            # Kept only when there is something to keep. An empty key file is
            # the usual first-run state, and the key pasted into it a minute
            # later has to be read then, not after a restart.
            self.keys = load_private_keys(required=True) or None
        config = load_config(
            self.path, require_credentials=True, mode=self.mode,
            private_keys=self.keys or [],
        )
        if self.on_load is not None:
            self.on_load(config)
        return config

    def forget_keys(self) -> None:
        self.keys = None

    def _apply_proxy(self) -> None:
        """Route through proxy.local as it is now -- re-read when it changes.

        Applied again only when the file changes, so an edit takes effect at
        the next action and an unchanged file does not log the same line
        before every one.
        """
        path = pathlib.Path(proxy.PROXY_FILE)
        try:
            stat = path.stat()
            version: object = (stat.st_mtime_ns, stat.st_size)
        except OSError:
            version = "absent"
        if version != self._proxy_version:
            proxy.configure()
            self._proxy_version = version


def _open_in_editor(path: str) -> None:
    """Open a file in the editor this machine has, and wait until it is closed.

    Notepad on Windows; $EDITOR, then nano, on Linux. With neither, the path
    is printed instead -- the server case, where whoever is at the keyboard
    already has their own way of editing a file.
    """
    import subprocess

    if os.name == "nt":
        command = ["notepad", path]
    else:
        editor = os.environ.get("EDITOR") or shutil.which("nano") or shutil.which("vi")
        if not editor:
            print(f"\n  No editor found. Edit this file, then choose Try again:\n    {path}")
            return
        command = [*editor.split(), path]
    print(f"\n  Opening {path} -- close the editor when you have saved it.")
    try:
        subprocess.run(command, check=False)
    except OSError as exc:
        print(f"  could not open an editor ({exc}). Edit the file by hand:\n    {path}")


def _reset_settings(config_path: str) -> None:
    """Replace the settings with the shipped ones, keeping a copy of the old.

    The copy is named `settings.yaml.bak-<time>`, beside it, so nothing the
    operator tuned is lost -- and git ignores it.
    """
    import datetime

    from .config import SETTINGS_TEMPLATE

    template = pathlib.Path(SETTINGS_TEMPLATE)
    if not template.exists():
        print(f"\n  {_shown(template)} is missing, so there is nothing to reset to -- "
              f"run {script('update')}.")
        return
    target = pathlib.Path(config_path)
    if target.exists():
        stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
        backup = target.with_name(f"{target.name}.bak-{stamp}")
        shutil.copyfile(target, backup)
        print(f"\n  Your old settings are kept as {_shown(backup)}")
    shutil.copyfile(template, target)
    print(f"  {_shown(target)} is now the shipped defaults. Check the sizes before Start.")


def _settings_problem(settings: Settings, problem: Exception) -> bool:
    """Show why the settings cannot be used, and offer the ways out.

    Returns False when the operator chose to leave. Every way of fixing it
    ends back at a fresh read, so the menu opens the moment it is fixed --
    with no restart, and no command prompt to find the message in.
    """
    from .config import PRIVATE_KEY_FILE, load_config

    # Logged so logs.txt has it as well; drawn below, so not on screen twice.
    log.error("cannot use the settings: %s", problem, extra={"console": False})

    # Which file to send them to. The settings file loading on its own means
    # the fault is in the key file -- or the proxy, which says so itself.
    is_proxy = isinstance(problem, proxy.ProxyError)
    file_ok = False
    if not is_proxy:
        try:
            load_config(settings.path, require_credentials=False, warn=False)
            file_ok = True
        except Exception:  # noqa: BLE001 - any failure means the file is the fault
            file_ok = False
    culprit = proxy.PROXY_FILE if is_proxy else (PRIVATE_KEY_FILE if file_ok else settings.path)

    print("\n" + _box("THE BOT CANNOT START YET", [
        f"Something in {culprit} needs fixing.",
        "Nothing has been sent to the exchange.",
    ]))
    for line in str(problem).splitlines() or [""]:
        print(f"  {line}")
    print(f"\n  The same message is in {LOG_FILE}.")
    print("\n  1. Try again           -- once you have fixed it")
    print(f"  2. Open {culprit} to fix it")
    if culprit == settings.path:
        print("  3. Reset to the shipped settings  -- your copy is kept")
    print("  0. Exit")
    try:
        choice = _ask("\n  > ")
    except Cancelled:
        return False
    if choice == "0":
        return False
    if choice == "2":
        _open_in_editor(str(pathlib.Path(culprit).resolve()))
    elif choice == "3" and culprit == settings.path:
        _reset_settings(settings.path)
    return True


def _locked(what: str, action: Callable[[Config], None]) -> Callable[[Config], None]:
    """`action`, holding the one-copy lock while it runs. See bulkdn/lock.py.

    For the items that trade, close or read the accounts. Held per item rather
    than for the menu's whole life: an open menu on a desk must not stop the
    Telegram service on the same machine from working while nobody uses it.
    """
    def run(config: Config) -> None:
        try:
            lock.acquire(what)
        except lock.Held as exc:
            print(f"\n  {exc}")
            _pause()
            return
        try:
            action(config)
        finally:
            lock.release()

    return run


def run_menu(settings: Settings) -> int:
    items = [main_item(label) for label in MAIN_ITEMS] + ["0. Exit"]
    # Each is handed the Config read for that choice.
    handlers: dict[str, Callable[[Config], None]] = {
        "Start": _locked("menu: start", _start),
        "Active Strategy": _locked("menu: status", _active_strategy),
        "History": _history,
        "Accounts Management": lambda config: _accounts_menu(config, settings.path, settings),
        "Configuration": lambda config: _configuration(config, settings.path),
        CLOSE_ALL_LABEL: _locked("menu: close all", _close_all),
        "Logs": lambda _config: _logs(),
        "Telegram Control": _locked(
            "menu: telegram control",
            lambda config: _telegram(config, settings.path, settings.mode),
        ),
    }
    actions = {
        str(number): handlers[label]
        for number, label in enumerate(MAIN_ITEMS, start=1)
    }

    while True:
        # Read again before every choice: what is shown and what an action
        # does are what the file says now. See Settings.
        try:
            config = settings.load()
        except (ConfigError, proxy.ProxyError) as exc:
            if not _settings_problem(settings, exc):
                return 1
            continue
        except (KeyboardInterrupt, EOFError):
            # Ctrl+C at the password prompt.
            print()
            return 130

        print("\n" + _box("DELTA-NEUTRAL BOT", items))
        print(f"  mainnet  {config.http_url}")
        try:
            choice = _ask("\n  > ")
        except Cancelled:
            # Ctrl+C or a closed input at the top level means leave. Looping
            # instead would spin forever on an input that is gone.
            return 0
        if choice == "0":
            return 0
        action = actions.get(choice)
        if action is None:
            print("  no such option")
            continue
        try:
            action(config)
        except Cancelled:
            # Whatever the prompt was about to write or send, it did not.
            print("  cancelled -- nothing was changed")
        except NoAccountTree as exc:
            print(f"\n  {exc}")
            _pause()
        except ConfigError as exc:
            print(f"\n  configuration error: {exc}")
            log.error("configuration error: %s", exc, extra={"console": False})
            _pause()
        except KeyboardInterrupt:
            print("\n  interrupted")
        except Exception as exc:  # noqa: BLE001 - the menu must survive anything
            print(f"\n  {type(exc).__name__}: {exc}")
            # The screen gets one line; the file gets the traceback, which is
            # what anyone asked to help will need.
            log.error("menu item %s failed", choice, exc_info=True, extra={"console": False})
            _pause()
