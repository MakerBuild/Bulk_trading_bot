"""Telegram reporting for an unattended run.

The bot is meant to be left alone for hours: it opens, holds, exits, and can
halt itself on a risk breach. Without a notification channel the only place a
halt appears is a console nobody is watching, which makes the kill switch much
less useful than it looks.

Notification never affects trading. Every send is wrapped so a Telegram outage,
a bad token, or a network fault cannot propagate into the strategy -- a bot that
stops trading because it could not send a message would be worse than one that
sends nothing.
"""

from __future__ import annotations

import asyncio
import contextlib
import html
import logging
import os
import re
import urllib.parse
from dataclasses import dataclass, field

import aiohttp
from .retry import describe

log = logging.getLogger(__name__)

# Telegram rejects messages past ~4096 characters. Each message is kept to
# this many characters of HTML as SENT -- escaped, tags included -- which is
# never fewer than Telegram counts, so it holds with room to spare.
_CHUNK = 1900
# A message whose caller-composed part leaves less room than this for the free
# text gets the free text in messages of its own instead.
_MIN_ROOM = 200
_TIMEOUT_S = 15

# Where `proxy.apply` puts the configured proxy. Read back from here rather
# than passed in, because the environment IS the proxy module's output: it sets
# these when proxy.local names one and clears them when it does not, so they
# say exactly what the rest of the bot is using -- and the Notifier is built
# deep inside Runtime, far from where the proxy file was read.
_PROXY_ENV = ("https_proxy", "HTTPS_PROXY", "all_proxy", "ALL_PROXY")

# Alert lines are gathered for this long and sent as one message, so an
# emergency stop that logs a dozen critical lines in a second arrives as one
# message rather than a dozen -- and a loop logging the same failure does not
# flood the chat. At most _ALERT_MAX_LINES per message; the rest are counted.
_ALERT_BATCH_S = 2.0
_ALERT_MAX_LINES = 15

# Said once per process, not once per message: a run sends one per cycle, and
# the same warning every few minutes buries everything else in the log.
_socks_warned = False


def telegram_proxy() -> str | None:
    """The proxy Telegram traffic should use, or None to go direct.

    aiohttp speaks HTTP proxies natively but needs `aiohttp_socks` for SOCKS,
    which install.bat does not install. So an http(s) proxy is used as it is,
    and a SOCKS one is skipped with a warning. Silently going direct would be
    the worst option: where BULK is blocked, api.telegram.org often is too,
    and "Telegram is quiet" would read as "nothing has happened".
    """
    global _socks_warned
    url = next((os.environ[name] for name in _PROXY_ENV if os.environ.get(name)), None)
    if not url:
        return None
    scheme = urllib.parse.urlsplit(url).scheme.lower()
    if scheme in ("http", "https"):
        return url
    if not _socks_warned:
        _socks_warned = True
        log.warning(
            "the %s proxy in proxy.local is not applied to Telegram messages "
            "(that needs the aiohttp_socks package), so they are sent directly. "
            "Trading traffic still goes through the proxy.",
            scheme,
        )
    return None


@dataclass
class TelegramConfig:
    # repr=False: the token is the bot's whole identity -- anyone holding it
    # can send as the bot -- and a Config repr prints every field of every
    # nested dataclass.
    bot_token: str = field(default="", repr=False)
    user_ids: list[int] = field(default_factory=list)

    @property
    def enabled(self) -> bool:
        return bool(self.bot_token and self.user_ids)


# The pauses before each further try of a message that did not go through.
_RETRY_S = (5.0, 15.0, 30.0, 60.0, 120.0)
# Those tries, held here: the loop itself keeps only a weak reference, and the
# notifier of a run is gone before the last of them. They outlive `drain`.
_RETRIES: set[asyncio.Task] = set()


class Notifier:
    """Sends run events to Telegram, or does nothing when unconfigured."""

    def __init__(self, config: TelegramConfig | None = None, *, label: str = "bulkdn"):
        self.config = config or TelegramConfig()
        self.label = label
        # Strong references to the sends running in the background. The event
        # loop holds only a weak one to a task, so a fire-and-forget task that
        # nothing else holds can be garbage-collected mid-flight -- the message
        # then never arrives, and nothing anywhere says so.
        self._pending: set[asyncio.Task] = set()
        # See `AlertHandler`: lines waiting for the next alert message, and the
        # loop they are handed to from whatever thread logged them.
        self._alerts: list[str] = []
        self._alerts_dropped = 0
        self._alert_loop: asyncio.AbstractEventLoop | None = None
        self._alert_timer: asyncio.TimerHandle | None = None

    @property
    def enabled(self) -> bool:
        return self.config.enabled

    def alert(self, line: str) -> None:
        """Queue one line for the next alert message. Safe from any thread.

        Position reads run in worker threads and log from there, so this hands
        the line to the loop rather than touching anything itself.
        """
        loop = self._alert_loop
        if not self.enabled or loop is None or loop.is_closed():
            return
        with contextlib.suppress(RuntimeError):  # the loop closed in between
            loop.call_soon_threadsafe(self._queue_alert, line)

    def _queue_alert(self, line: str) -> None:
        if len(self._alerts) < _ALERT_MAX_LINES:
            self._alerts.append(line)
        else:
            self._alerts_dropped += 1
        if self._alert_timer is None:
            self._alert_timer = asyncio.get_running_loop().call_later(
                _ALERT_BATCH_S, self._flush_alerts
            )

    def _flush_alerts(self) -> None:
        if self._alert_timer is not None:
            self._alert_timer.cancel()
            self._alert_timer = None
        if not self._alerts:
            return
        text = "\n".join(self._alerts)
        if self._alerts_dropped:
            text += f"\n... and {self._alerts_dropped} more -- see logs.txt"
        self._alerts, self._alerts_dropped = [], 0
        self.send_soon(self.error(text))

    async def send(
        self, text: str = "", *, prefix: str = "", plain: str = "", pre: bool = False
    ) -> None:
        """Deliver a message -- several, if it is long. No-op when unconfigured.

        `text` is HTML the caller composed, and short. `plain` is free text of
        any length -- a halt reason, a batch of alert lines, a report -- and
        follows it. Long free text is split BEFORE it is escaped, and each
        piece is escaped and, with `pre`, wrapped in `<pre>` on its own.

        It used to be the other way round: the finished HTML was cut every
        1900 characters, through the middle of a `<pre>` or an `&amp;`, and
        Telegram refused each such piece ("can't parse entities") -- so the
        long messages, which are the halts and the MANUAL ACTION alerts, were
        the ones that vanished.
        """
        if not self.enabled:
            return

        lead = f"<b>{html.escape(self.label)}</b>"
        if prefix:
            lead += f" {html.escape(prefix)}"
        if text:
            lead += f"\n\n{text}"

        try:
            async with aiohttp.ClientSession() as session:
                proxy = telegram_proxy()
                for message in _compose(lead, plain, pre=pre):
                    for user_id in self.config.user_ids:
                        await self._send_one(session, user_id, message, proxy=proxy)
        except Exception as exc:  # noqa: BLE001 - reporting must never break trading
            log.warning("telegram notification failed: %s", self._redacted(describe(exc)))

    def _redacted(self, text: str) -> str:
        """`text` with the bot token masked.

        The token sits in the request URL, and aiohttp puts that URL into its
        errors -- a proxy or Cloudflare answering with an HTML page raises
        ContentTypeError naming it in full. Logged as it was, the token went
        into logs.txt, the file operators send when asking for help.
        """
        token = self.config.bot_token
        return text.replace(token, "<bot-token>") if token else text

    async def _send_one(
        self,
        session: aiohttp.ClientSession,
        user_id: int,
        text: str,
        *,
        proxy: str | None = None,
    ) -> None:
        """Send one message to one recipient, as plain text if its HTML is refused.

        A message Telegram cannot parse used to be logged and dropped. Its
        words matter more than its bold, so it is sent again without
        formatting: tags stripped, entities turned back into characters.
        """
        wait = await self._attempt(session, user_id, text, proxy=proxy)
        if wait is not None:
            # In the background: some callers are about to trade.
            task = asyncio.get_running_loop().create_task(self._again(user_id, text, wait))
            _RETRIES.add(task)
            task.add_done_callback(_RETRIES.discard)

    async def _again(self, user_id: int, text: str, wait: float | None) -> None:
        """Send a message that failed until it goes through, for a few minutes.

        A lost one could be the halt, or "close it by hand" -- and a halt for a
        lost connection is sent exactly while the connection is lost.
        """
        for pause in _RETRY_S:
            await asyncio.sleep(max(wait or 0.0, pause))
            try:
                async with aiohttp.ClientSession() as session:
                    wait = await self._attempt(session, user_id, text, proxy=telegram_proxy())
            except Exception as exc:  # noqa: BLE001 - e.g. no session could be opened
                log.warning("telegram retry failed: %s", self._redacted(describe(exc)))
                continue
            if wait is None:
                return
        log.warning("a telegram message to %s could not be delivered", user_id)

    async def _attempt(
        self, session: aiohttp.ClientSession, user_id: int, text: str, *, proxy: str | None = None
    ) -> float | None:
        """Send once. None when done with it, sent or refused for good; else the
        seconds to wait before trying again."""
        try:
            payload = await self._post(session, user_id, text, html_mode=True, proxy=proxy)
            if not payload.get("ok") and _parse_refused(payload):
                log.warning(
                    "telegram could not parse a message to %s (%s) -- sending it "
                    "as plain text",
                    user_id, self._redacted(str(payload.get("description"))),
                )
                payload = await self._post(
                    session, user_id, _as_plain(text), html_mode=False, proxy=proxy
                )
            if not payload.get("ok"):
                log.warning(
                    "telegram rejected message to %s: %s",
                    user_id, self._redacted(str(payload)),
                )
                code = int(payload.get("error_code") or 0)
                if code == 429 or code >= 500:
                    asked = (payload.get("parameters") or {}).get("retry_after")
                    return float(asked or 0.0)
            return None
        except Exception as exc:  # noqa: BLE001 - one bad recipient must not stop the rest
            log.warning(
                "telegram send to %s failed: %s", user_id, self._redacted(describe(exc))
            )
            return 0.0

    async def _post(
        self,
        session: aiohttp.ClientSession,
        user_id: int,
        text: str,
        *,
        html_mode: bool,
        proxy: str | None,
    ) -> dict:
        body = {"chat_id": user_id, "text": text, "disable_web_page_preview": True}
        if html_mode:
            body["parse_mode"] = "HTML"
        async with session.post(
            f"https://api.telegram.org/bot{self.config.bot_token}/sendMessage",
            json=body,
            timeout=aiohttp.ClientTimeout(total=_TIMEOUT_S),
            proxy=proxy,
        ) as response:
            payload = await response.json()
        return payload if isinstance(payload, dict) else {"ok": False, "result": payload}

    # -- event helpers -----------------------------------------------------
    #
    # Named for what happened rather than taking free text, so the wording of a
    # given event stays consistent across the places that raise it.

    async def run_started(self, *, endpoint: str, master: str, sub1: str, dry_run: bool) -> None:
        mode = "DRY-RUN" if dry_run else "LIVE"
        await self.send(
            f"mode: <b>{mode}</b>\n"
            f"endpoint: {html.escape(endpoint)}\n"
            f"master: <code>{html.escape(master)}</code>\n"
            f"sub1: <code>{html.escape(sub1)}</code>",
            prefix="▶️ started",
        )

    async def cycle_complete(self, *, cycle: int, of: int | None, detail: str = "") -> None:
        """Report a finished cycle WITHOUT waiting for Telegram.

        The strategy awaits this between cycles, and a send can take up to
        `_TIMEOUT_S` per chunk per recipient -- on a slow or blocked network,
        tens of seconds in which that leg could not start its next cycle. A
        progress report is not worth a second of trading, so it goes out in
        the background, the way the halt alert does. Still `async`, so every
        existing `await` of it keeps working and simply returns at once.
        """
        target = f"/{of}" if of else ""
        text = f"cycle <b>{cycle}{target}</b> complete"
        self.send_soon(self.send(text, prefix="✅", plain=detail))

    async def halted(self, reason: str) -> None:
        await self.send(
            "<b>trading stopped</b>",
            prefix="🛑 HALT",
            plain=f"{reason}\n\nOrders cancelled and positions flattened.",
        )

    async def run_finished(self, *, cycles: int, detail: str = "") -> None:
        text = f"run finished after <b>{cycles}</b> cycle(s)"
        await self.send(text, prefix="🏁", plain=detail)

    async def error(self, message: str) -> None:
        await self.send(prefix="⚠️ error", plain=message, pre=True)

    def send_soon(self, coro) -> None:
        """Fire a notification without making the caller wait for it.

        Used on paths where the bot is shutting down or reacting to a fill and
        should not block on a network round-trip to Telegram.
        """
        # The caller has already built the coroutine, so every path out of here
        # has to either schedule it or close it -- dropping it leaks it.
        if not self.enabled:
            coro.close()
            return
        try:
            task = asyncio.get_running_loop().create_task(coro)
        except RuntimeError:
            # No loop running: the caller is synchronous and the message is not
            # worth spinning one up for.
            coro.close()
            return
        # Held until done -- see `_pending`.
        self._pending.add(task)
        task.add_done_callback(self._pending.discard)

    async def drain(self, timeout_s: float = 5.0) -> None:
        """Give background sends a moment to finish before the loop closes.

        `asyncio.run` cancels whatever is still pending when the run returns,
        so without this the last cycle's report -- or a halt alert fired a
        second before shutdown -- is cancelled mid-send. Bounded, because a
        Telegram outage must not hold up the process exiting.
        """
        # Alerts still gathering go now: the process is about to exit, and
        # the line that says why is usually among them.
        self._flush_alerts()
        pending = [task for task in self._pending if not task.done()]
        if not pending:
            return
        _done, still = await asyncio.wait(pending, timeout=timeout_s)
        if still:
            log.warning(
                "%d telegram notification(s) still unsent after %.0fs -- "
                "dropped at shutdown",
                len(still),
                timeout_s,
            )
            for task in still:
                task.cancel()


# The halt's own log lines. See `AlertHandler.emit`.
_HALT_LINES = ("HALT:", "halted:")


class AlertHandler(logging.Handler):
    """Forwards the log lines that need a person to Telegram.

    The bot is left alone for hours, and until now only halts, cycles and the
    start and end of a run reached Telegram. A crash, "COULD NOT CLOSE ... by
    hand" and "MANUAL ACTION REQUIRED" went to the log alone -- the lines that
    most need someone, in a file nobody reads until later.

    Forwarded: exactly the records logged with `extra={"alert": True}`. The
    line that needs a person says so where it is written. This used to be
    decided here by reading the text -- every CRITICAL line not starting
    "HALT:", anything containing "MANUAL ACTION REQUIRED", a record whose
    message was exactly "run failed" -- so rewording a log line silently
    changed what reached the phone, and nothing at the call site said so.

    A forwarded record that carries an exception has it appended, so a crash
    says what it was. The one flagged line NOT forwarded is the halt's own
    ("HALT: ..."/"halted: ..."), which has a message of its own already.
    """

    def __init__(self, notifier: Notifier):
        super().__init__(level=logging.NOTSET)
        self.notifier = notifier

    def emit(self, record: logging.LogRecord) -> None:
        # A failed send logs a warning from here, and must not come back.
        if record.name == __name__ or not getattr(record, "alert", False):
            return
        try:
            message = record.getMessage()
        except Exception:  # noqa: BLE001 - a bad format string is not our problem here
            return
        if message.startswith(_HALT_LINES):
            # The halt is flagged like any line that needs a person, but it
            # already has a message of its own: `Strategy._trigger_halt`
            # sends `Notifier.halted`. Forwarded as well, it arrived twice.
            return
        if record.exc_info and record.exc_info[1]:
            message = f"{message}: {describe(record.exc_info[1])}"
        self.notifier.alert(message)

    def attach(self, logger: logging.Logger) -> None:
        """Start forwarding. Called from inside the running loop."""
        self.notifier._alert_loop = asyncio.get_running_loop()
        logger.addHandler(self)

    def detach(self, logger: logging.Logger) -> None:
        logger.removeHandler(self)


def _compose(lead: str, plain: str, *, pre: bool = False) -> list[str]:
    """The messages for HTML `lead` followed by free text `plain`.

    `plain` is split first and escaped piece by piece, so no tag and no entity
    is ever cut. A `lead` too long for one message -- it is the caller's HTML,
    and a caller is meant to keep it short -- is sent as free text too rather
    than cut.
    """
    wrap = (lambda piece: f"<pre>{html.escape(piece)}</pre>") if pre else html.escape
    overhead = len("<pre></pre>") if pre else 0
    if len(lead) > _CHUNK:
        plain = _as_plain(lead) + (f"\n\n{plain}" if plain else "")
        lead, pre, wrap, overhead = "", False, html.escape, 0
    if not plain:
        return [lead]
    room = _CHUNK - len(lead) - 1 - overhead
    if not lead or room < _MIN_ROOM:
        messages = [lead] if lead else []
        return messages + [wrap(piece) for piece in _pieces(plain, _CHUNK - overhead)]
    pieces = _pieces(plain, _CHUNK - overhead, first=room)
    return [f"{lead}\n{wrap(pieces[0])}"] + [wrap(piece) for piece in pieces[1:]]


def _pieces(text: str, limit: int, *, first: int | None = None) -> list[str]:
    """Split plain text so each piece, once escaped, is at most `limit` long.

    At line breaks where it can, so a log line stays whole; a single line
    longer than a piece is cut between characters, which is safe because
    nothing has been escaped yet. `first` is the room in the first piece, when
    it shares a message with something else.
    """
    pieces: list[str] = []
    current, used = "", 0
    budget = first if first is not None else limit

    def flush() -> None:
        nonlocal current, used, budget
        pieces.append(current)
        current, used, budget = "", 0, limit

    for line in text.splitlines(keepends=True):
        cost = len(html.escape(line))
        if used + cost <= budget:
            current, used = current + line, used + cost
            continue
        if current:
            flush()
        if cost <= budget:
            current, used = line, cost
            continue
        for char in line:
            step = len(html.escape(char))
            if used + step > budget:
                flush()
            current, used = current + char, used + step
    if current or not pieces:
        pieces.append(current)
    return pieces


def _parse_refused(payload: dict) -> bool:
    """Whether Telegram refused a message for its HTML, not for anything else."""
    description = str(payload.get("description") or "").lower()
    return payload.get("error_code") == 400 and "parse entities" in description


_TAG = re.compile(r"<[^>]+>")


def _as_plain(text: str) -> str:
    """HTML as the plain text it displays: tags dropped, entities decoded."""
    return html.unescape(_TAG.sub("", text))
