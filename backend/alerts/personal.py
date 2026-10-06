"""Personal Telegram alerts for each person's own Hot Stocks.

Two things happen, in one background loop on the server:

* **Messages to the bot are read** (``getUpdates``). ``/start <code>`` from the
  one-time link in someone's account menu connects that chat to their
  account; ``/stop`` pauses it; ``/link`` answers with the current dashboard
  link; ``/alerts`` lists their switched-on price alerts (sent by
  :mod:`backend.alerts.prices`); ``/status`` and ``/help`` explain.
* **New items are sent.** About once a minute, each connected person gets the
  events that arrived for *their own* Hot Stocks since they connected (and
  since they added the stock), as one message per few items. A report that
  later becomes CONFIRMED or DENIED is sent once more, as an update.

What keeps it honest and quiet:

* only the person's own stocks - never anyone else's;
* each item carries its confirmation status, and unconfirmed items (off by
  default) come in their own message under an "unconfirmed" heading, never
  mixed in with confirmed news;
* routine compliance filings are left out; nothing older than
  ``lookback_hours`` is sent, so adding a stock does not bring last week's news;
* a chat that blocked the bot is paused, not retried forever.

It reads messages only once the owner's chat is known (``TELEGRAM_CHAT_ID``):
until then the keeper uses the same bot's messages to find that chat, and
reading them here would take them away from it.
"""

from __future__ import annotations

import asyncio
import html
import time
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from backend.alerts.telegram_bot import TelegramApi, TelegramError, bot_token, owner_chat
from backend.config import paths
from backend.database.base import Database
from backend.database.repositories.telegram import PREFERENCE_FOR_STATUS, TelegramRepository
from backend.database.repositories.users import UserRepository
from backend.database.repositories.watchlist import WatchlistRepository
from backend.entities import nifty500
from backend.utils.logging_setup import get_logger
from backend.utils.timeutils import (
    PRECISION_DAY,
    PRECISION_HOUR,
    format_ist_full,
    format_precision,
    from_db,
    now_utc,
    to_db,
)

logger = get_logger(__name__)

#: Written by the server's keeper whenever the public link changes.
PUBLIC_LINK_FILE = paths.DATA_DIR / "logs" / "public-link.txt"

STATUS_LABEL = {
    "CONFIRMED": "✅ CONFIRMED",
    "REPORTED": "📰 REPORTED",
    "UNCONFIRMED": "⚠️ UNCONFIRMED - not verified",
    "RUMOUR": "⚠️ RUMOUR - not verified",
    "DENIED": "❌ DENIED by the company",
}
UNCONFIRMED_STATUSES = {"UNCONFIRMED", "RUMOUR"}
FINAL_STATUSES = {"CONFIRMED", "DENIED"}

#: After a Nifty 500 stock's name in a message.
NIFTY500_TAG = "🟣 Nifty 500"

#: Readable names for the source ids in config/sources.yaml.
OUTLETS = (
    ("nse_", "NSE"), ("bse_", "BSE"), ("sebi", "SEBI"), ("rbi", "RBI"),
    ("economic_times", "Economic Times"), ("business_standard", "Business Standard"),
    ("mint", "Mint"), ("businessline", "BusinessLine"), ("moneycontrol", "Moneycontrol"),
    ("financial_express", "Financial Express"), ("screener", "Screener"),
)

HELP = (
    "<b>Stock Market Intelligence alerts</b>\n"
    "You get a message here when news or a filing arrives for <b>your</b> Hot Stocks, "
    "and when a price reaches one of <b>your</b> price alerts.\n\n"
    "To connect: open the dashboard, click your name at the top right, choose "
    "<b>Telegram alerts</b> and press <b>Connect</b>.\n\n"
    "/status - what is connected here\n"
    "/alerts - your price alerts that are switched on\n"
    "/link - the current dashboard link\n"
    "/stop - pause alerts (turn them back on from the dashboard)"
)
EXPIRED = (
    "That connect link has expired or was already used. Open the dashboard, click "
    "your name at the top right, choose <b>Telegram alerts</b> and press "
    "<b>Connect</b> again."
)
NOT_CONNECTED = "No dashboard account is connected to this chat. Send /help to see how."


def outlet_name(source: str | None) -> str:
    name = (source or "").lower()
    for prefix, label in OUTLETS:
        if name.startswith(prefix):
            return label
    return name.replace("_", " ").title()


def dashboard_link() -> str | None:
    """The current public link, if this is the server and the keeper wrote one."""
    try:
        text = PUBLIC_LINK_FILE.read_text(encoding="utf-8").strip().splitlines()
    except OSError:
        return None
    link = text[0].strip() if text else ""
    return link if link.startswith("https://") else None


def _chat_name(chat: dict[str, Any]) -> str:
    if chat.get("title"):
        return str(chat["title"])
    name = f"{chat.get('first_name') or ''} {chat.get('last_name') or ''}".strip()
    return name or (f"@{chat['username']}" if chat.get("username") else "this chat")


@dataclass(slots=True)
class Item:
    event_id: int
    status: str
    #: "new", or "update" for a report that has since been confirmed or denied
    kind: str
    symbol: str | None
    company: str | None
    headline: str
    event_type: str | None
    sentiment: str | None
    value_text: str | None
    when: str
    sources: list[str] = field(default_factory=list)
    url: str | None = None
    #: The stock is in NSE's Nifty 500 list.
    nifty500: bool = False


@dataclass(slots=True)
class Outgoing:
    user_id: int
    chat_id: str
    text: str
    items: list[Item]


class PersonalAlerts:
    """Reads the bot's messages and sends each person their own alerts."""

    def __init__(self, db: Database, settings, *, api: TelegramApi | None = None) -> None:
        self.db = db
        self.settings = settings
        self._api = api
        self.repo = TelegramRepository(db)

    # --- readiness ----------------------------------------------------------

    def api(self) -> TelegramApi | None:
        if self._api is not None:
            return self._api
        token = bot_token()
        return TelegramApi(token) if token else None

    def ready(self) -> bool:
        """Switched on, a bot token, and the owner's chat already known."""
        return bool(
            self.settings.telegram_alerts.enabled
            and (self._api is not None or bot_token())
            and (self._api is not None or owner_chat())
        )

    # --- messages to the bot -----------------------------------------------

    async def poll(self, *, timeout: int = 0) -> int:
        """Read new messages to the bot and answer them. Returns how many."""
        api = self.api()
        if api is None:
            return 0
        offset = await asyncio.to_thread(self.repo.offset)
        updates = await api.get_updates(offset=offset, timeout=timeout)
        handled = 0
        for update in updates:
            # Moved past first: a message whose handling fails is not retried
            # on every poll forever.
            await asyncio.to_thread(self.repo.set_offset, int(update["update_id"]) + 1)
            message = update.get("message") or {}
            chat = message.get("chat") or {}
            text = (message.get("text") or "").strip()
            if not chat.get("id") or not text.startswith("/"):
                continue
            reply = await asyncio.to_thread(self.handle_command, text, chat)
            if reply:
                try:
                    await api.send_message(chat["id"], reply)
                except TelegramError as exc:
                    logger.warning("telegram: could not answer a command: %s", exc)
            handled += 1
        await asyncio.to_thread(self.repo.mark_polled)
        return handled

    def handle_command(self, text: str, chat: dict[str, Any]) -> str | None:
        parts = text.split()
        command = parts[0].split("@", 1)[0].lower()
        argument = parts[1] if len(parts) > 1 else ""
        chat_id = str(chat["id"])

        if command == "/start":
            if not argument:
                return HELP
            user_id = self.repo.redeem_code(argument)
            if user_id is None:
                return EXPIRED
            user = UserRepository(self.db).get(user_id)
            if user is None or user["blocked"]:
                return EXPIRED
            self.repo.link(user_id, chat_id=chat_id, chat_name=_chat_name(chat))
            watched = WatchlistRepository(self.db, user_id=user_id).stats().get("active", 0)
            logger.info("telegram: %s connected a chat for alerts", user["username"])
            return (
                f"✅ Connected to <b>{html.escape(user['username'])}</b>.\n"
                f"You will get a message here when news or a filing arrives for your "
                f"{watched} Hot Stock{'s' if watched != 1 else ''}"
                + (" (add some on the dashboard)" if not watched else "")
                + ".\nPrice alerts you set on the dashboard (Hot Stocks → Price alerts) arrive here too."
                + "\n\n/stop pauses alerts · /link gives the dashboard link · /alerts lists your price alerts"
            )

        accounts = [row for row in self.repo.accounts_for_chat(chat_id) if not row["blocked"]]
        if command == "/stop":
            if not accounts:
                return NOT_CONNECTED
            self.repo.pause_chat(chat_id, reason="paused from Telegram (/stop)")
            return (
                "⏸ Alerts paused. Turn them back on from the dashboard: your name at "
                "the top right → Telegram alerts."
            )
        if command in ("/link", "/site", "/dashboard"):
            if not accounts:
                return NOT_CONNECTED
            link = dashboard_link()
            return f"The dashboard: {html.escape(link)}" if link else "No public link is available right now."
        if command == "/alerts":
            if not accounts:
                return NOT_CONNECTED
            from backend.alerts.prices import listing
            from backend.database.repositories.price_alerts import PriceAlertRepository

            repo = PriceAlertRepository(self.db)
            members = nifty500.members(self.db)
            parts = []
            for row in accounts:
                text = listing(repo.for_user(int(row["user_id"])), members)
                parts.append(f"<b>{html.escape(row['username'])}</b>\n{text}" if len(accounts) > 1 else text)
            return "\n\n".join(parts)
        if command == "/status":
            if not accounts:
                return NOT_CONNECTED
            lines = ["Connected here:"]
            for row in accounts:
                state = "paused" if row["paused"] else "on"
                lines.append(f"• <b>{html.escape(row['username'])}</b> - alerts {state}")
            return "\n".join(lines)
        return HELP

    # --- sending alerts -------------------------------------------------------

    async def sweep(self) -> dict[str, int]:
        """Send everything due. Returns counts of messages sent and failed."""
        api = self.api()
        if api is None:
            return {"sent": 0, "failed": 0}
        outgoing = await asyncio.to_thread(self.due_messages)
        sent = failed = 0
        for message in outgoing:
            try:
                await api.send_message(message.chat_id, message.text)
            except TelegramError as exc:
                failed += 1
                if exc.chat_gone:
                    await asyncio.to_thread(
                        self.repo.pause_chat,
                        message.chat_id,
                        reason="Telegram says this chat is gone or the bot was blocked - connect again",
                    )
                elif exc.status == 429:
                    break  # Telegram asked to slow down: the rest go next sweep
                else:
                    await asyncio.to_thread(self.repo.record_delivery, message.user_id, error=exc.description)
                continue
            await asyncio.to_thread(self._mark_sent, message)
            sent += 1
        return {"sent": sent, "failed": failed}

    def _mark_sent(self, message: Outgoing) -> None:
        for item in message.items:
            self.repo.record_sent(message.user_id, item.event_id, item.status)
        self.repo.record_delivery(message.user_id, error=None)

    def due_messages(self) -> list[Outgoing]:
        config = self.settings.telegram_alerts
        floor = to_db(now_utc() - timedelta(hours=config.lookback_hours))
        link = dashboard_link()
        out: list[Outgoing] = []
        for account in self.repo.active_links():
            user_id = int(account["user_id"])
            since = max(account["linked_at"], floor)
            rows = self.db.query(
                """
                SELECT e.id, e.canonical_headline, e.confirmation_status, e.event_type,
                       e.sentiment, e.event_at, e.event_at_precision, e.first_seen_at,
                       e.financial_value_text, s.nse_symbol, s.company_name,
                       s.index_membership_json
                FROM events e
                JOIN watchlist w ON w.security_id = e.primary_security_id
                                AND w.user_id = ? AND w.removed_at IS NULL
                JOIN securities s ON s.id = e.primary_security_id
                WHERE e.first_seen_at >= ? AND e.first_seen_at >= w.added_at
                ORDER BY e.first_seen_at
                LIMIT 200
                """,
                [user_id, since],
            )
            if not rows:
                continue
            ids = [int(row["id"]) for row in rows]
            already = self.repo.sent_statuses(user_id, ids)
            routine = self._procedural(ids) if config.skip_procedural else set()

            due: list[dict[str, Any]] = []
            for row in rows:
                event_id = int(row["id"])
                status = row["confirmation_status"]
                wanted = PREFERENCE_FOR_STATUS.get(status)
                if wanted is None or not account[wanted] or event_id in routine:
                    continue
                before = already.get(event_id)
                if before is None:
                    kind = "new"
                elif status in FINAL_STATUSES and before not in FINAL_STATUSES:
                    kind = "update"
                else:
                    continue
                due.append({**row, "kind": kind})
            if not due:
                continue

            details = self._sources([int(row["id"]) for row in due])
            items = [self._item(row, details.get(int(row["id"]), ([], None))) for row in due]
            # Unconfirmed items get their own message and heading: never mixed
            # in with confirmed news.
            confirmed = [item for item in items if item.status not in UNCONFIRMED_STATUSES]
            unconfirmed = [item for item in items if item.status in UNCONFIRMED_STATUSES]
            size = config.max_items_per_message
            for group, unverified in ((confirmed, False), (unconfirmed, True)):
                for start in range(0, len(group), size):
                    chunk = group[start : start + size]
                    out.append(
                        Outgoing(
                            user_id=user_id,
                            chat_id=str(account["chat_id"]),
                            text=render(chunk, unverified=unverified, link=link),
                            items=chunk,
                        )
                    )
        return out

    def _procedural(self, event_ids: list[int]) -> set[int]:
        """Events backed only by compliance paperwork (see sources.official)."""
        from backend.sources.official import is_procedural_filing

        holes = ", ".join("?" for _ in event_ids)
        verdict: dict[int, bool] = {}
        for row in self.db.query(
            f"""
            SELECT ae.event_id, a.category, a.subject
            FROM article_events ae JOIN announcements a ON a.article_id = ae.article_id
            WHERE ae.event_id IN ({holes})
            """,
            event_ids,
        ):
            event_id = int(row["event_id"])
            verdict[event_id] = verdict.get(event_id, True) and is_procedural_filing(
                row["category"], row["subject"]
            )
        return {event_id for event_id, routine in verdict.items() if routine}

    def _sources(self, event_ids: list[int]) -> dict[int, tuple[list[str], str | None]]:
        """Each event's outlets, and the link to read it at - an official one first."""
        holes = ", ".join("?" for _ in event_ids)
        rows = self.db.query(
            f"""
            SELECT ae.event_id, s.name, s.tier, a.url
            FROM article_events ae
            JOIN articles a ON a.id = ae.article_id
            JOIN sources s ON s.id = a.source_id
            WHERE ae.event_id IN ({holes})
            ORDER BY CASE WHEN s.tier LIKE 'official%' THEN 0 ELSE 1 END, a.detected_at
            """,
            event_ids,
        )
        out: dict[int, tuple[list[str], str | None]] = {}
        for row in rows:
            names, url = out.get(int(row["event_id"]), ([], None))
            outlet = outlet_name(row["name"])
            if outlet not in names:
                names.append(outlet)
            out[int(row["event_id"])] = (names, url or row["url"])
        return out

    @staticmethod
    def _item(row: dict[str, Any], detail: tuple[list[str], str | None]) -> Item:
        # Shown only as precisely as it is known: a date-only filing never
        # gets a clock time. With no event time at all, when it was first seen.
        if row["event_at"] and row["event_at_precision"] in (PRECISION_DAY, PRECISION_HOUR):
            when = format_precision(from_db(row["event_at"]), row["event_at_precision"])
        elif row["event_at"]:
            when = format_ist_full(from_db(row["event_at"]))
        else:
            when = f"seen {format_ist_full(from_db(row['first_seen_at']))}"
        return Item(
            event_id=int(row["id"]),
            status=row["confirmation_status"],
            kind=row["kind"],
            symbol=row["nse_symbol"],
            company=row["company_name"],
            headline=row["canonical_headline"],
            event_type=(row["event_type"] or "").replace("_", " ").capitalize() or None,
            sentiment=row["sentiment"],
            value_text=row["financial_value_text"],
            when=when,
            sources=detail[0],
            url=detail[1],
            nifty500=nifty500.in_index(row["index_membership_json"]),
        )

    # --- the loop -------------------------------------------------------------

    async def run_forever(self) -> None:
        """Poll the bot and send alerts until cancelled. Never raises."""
        sweep_every = self.settings.telegram_alerts.sweep_seconds
        last_sweep = 0.0
        backoff = 5.0
        logger.info("personal Telegram alerts: started")
        while True:
            try:
                if not self.ready():
                    await asyncio.sleep(60)
                    continue
                await self.poll(timeout=25)
                if time.monotonic() - last_sweep >= sweep_every:
                    last_sweep = time.monotonic()
                    result = await self.sweep()
                    if result["sent"] or result["failed"]:
                        logger.info(
                            "personal Telegram alerts: %d sent, %d failed", result["sent"], result["failed"]
                        )
                backoff = 5.0
            except asyncio.CancelledError:
                raise
            except TelegramError as exc:
                await asyncio.to_thread(self.repo.mark_polled, error=str(exc))
                # Another reader of the same bot (409), a revoked token (401/404),
                # or no network: wait and try again, longer each time.
                wait = 600.0 if exc.bad_token else max(backoff, 30.0 if exc.status == 409 else backoff)
                logger.warning("personal Telegram alerts: %s - retrying in %ds", exc, int(wait))
                await asyncio.sleep(wait)
                backoff = min(backoff * 2, 300.0)
            except Exception as exc:  # noqa: BLE001 - the loop must survive anything
                logger.exception("personal Telegram alerts failed: %s", type(exc).__name__)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 300.0)


def render(items: list[Item], *, unverified: bool, link: str | None) -> str:
    """One Telegram message (HTML) for a few items."""
    esc = html.escape
    count = len(items)
    if unverified:
        lines = [
            f"<b>⚠️ Unconfirmed - {count} item{'s' if count != 1 else ''} about your Hot Stocks</b>",
            "<i>Not verified by any official source. Leads, not facts.</i>",
        ]
    else:
        lines = [f"<b>🔥 Your Hot Stocks - {count} new item{'s' if count != 1 else ''}</b>"]
    for item in items:
        lines.append("")
        name = f"<b>{esc(item.symbol)}</b> · {esc(item.company or '')}" if item.symbol else f"<b>{esc(item.company or 'Unknown company')}</b>"
        name = name.rstrip(" ·")
        lines.append(f"{name} · {NIFTY500_TAG}" if item.nifty500 else name)
        if item.kind == "update":
            lines.append(f"⬆️ Now {STATUS_LABEL.get(item.status, item.status)}")
        else:
            bits = [STATUS_LABEL.get(item.status, item.status)]
            if item.event_type:
                bits.append(esc(item.event_type))
            if item.sentiment:
                bits.append(esc(item.sentiment))
            lines.append(" · ".join(bits))
        headline = esc(item.headline)
        if item.value_text and item.value_text not in item.headline:
            headline += f" - <b>{esc(item.value_text)}</b>"
        lines.append(headline)
        sources = ", ".join(item.sources[:2]) + (f" +{len(item.sources) - 2} more" if len(item.sources) > 2 else "")
        lines.append(f"<i>{esc(item.when)}{' · ' + esc(sources) if sources else ''}</i>")
        if item.url:
            lines.append(f'<a href="{esc(item.url, quote=True)}">Read the original</a>')
    if link:
        lines.extend(["", f'<a href="{esc(link, quote=True)}">Open the dashboard</a>'])
    return "\n".join(lines)


__all__ = ["NIFTY500_TAG", "PersonalAlerts", "dashboard_link", "outlet_name", "render"]
