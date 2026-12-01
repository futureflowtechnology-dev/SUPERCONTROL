"""Monitoring engine: probe every chat, decide what is a real problem, alert the admin.

Nothing is ever posted into the monitored chats - only read-only API calls
(getChat, getChatMember, getChatMemberCount) are used.
"""
from __future__ import annotations

import asyncio
import html
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from aiogram import Bot
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramMigrateToChat,
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramServerError,
)
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

import db
import stats
from config import get_settings

logger = logging.getLogger(__name__)

CONFIRM_CHECKS = 2          # an "unreachable" result must repeat this many times before alerting
CHECK_PAUSE = 0.5           # seconds between two chats in one cycle (gentle on the API)
FIRST_CYCLE_DELAY = 10      # seconds after startup before the first cycle
MIN_MEMBER_DROP = 10        # ignore member drops smaller than this many people
EVENT_RETENTION_DAYS = 60
OWNER_REFRESH_HOURS = 24    # how often the chat owner is re-read (change = alert)
LOST_ACCESS_MARKERS = (
    "channel_private", "forbidden", "kicked", "deactivated", "not a member", "peer_id_invalid",
)

esc = html.escape


@dataclass
class Probe:
    """Result of looking at one chat."""

    transient: bool = False                  # Telegram hiccup: say nothing, retry next cycle
    migrated_to: Optional[int] = None
    reachable: bool = False
    hard: list[str] = field(default_factory=list)    # chat unreachable / bot removed (needs confirming)
    soft: list[str] = field(default_factory=list)    # bot lost rights etc. (deterministic)
    events: list[str] = field(default_factory=list)  # one-off suspicious changes
    title: str = ""
    username: Optional[str] = None
    member_count: Optional[int] = None
    bot_status: str = ""
    can_post: Optional[bool] = None
    owner_fetched: bool = False
    owner: Optional[tuple] = None  # (user_id, full_name, username, anonymous)


def status_of(member: Any) -> str:
    return str(getattr(member.status, "value", member.status))


async def _api(call: Any, *args: Any) -> Any:
    """Call the Bot API, waiting out flood limits (up to 3 tries)."""
    for _ in range(3):
        try:
            return await call(*args)
        except TelegramRetryAfter as exc:
            await asyncio.sleep(exc.retry_after + 1)
    raise asyncio.TimeoutError("flood-wait retries exhausted")


# ------------------------------------------------------------------ alerts
async def notify_admin(bot: Bot, text: str, chat_id: Optional[int] = None) -> bool:
    markup = None
    if chat_id is not None:
        markup = InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="🔎 Open chat", callback_data=f"c:o:{chat_id}")]]
        )
    for _ in range(3):
        try:
            await bot.send_message(get_settings().admin_id, text[:4096], reply_markup=markup)
            return True
        except TelegramRetryAfter as exc:
            await asyncio.sleep(exc.retry_after + 1)
        except TelegramForbiddenError:
            logger.warning("Cannot DM the admin - press /start in the bot first")
            return False
        except TelegramBadRequest:
            logger.warning("Bad request while alerting the admin", exc_info=True)
            return False
        except (TelegramNetworkError, TelegramServerError):
            await asyncio.sleep(2)
    return False


def alert_text(icon: str, headline: str, title: str, kind: str, chat_id: int, detail: str, note: str = "") -> str:
    lines = [
        f"{icon} <b>{esc(headline)}</b>",
        f"📛 <b>{esc(title)}</b> • {esc(kind)} • <code>{chat_id}</code>",
        esc(detail),
    ]
    if note:
        lines.append(f"<i>{esc(note)}</i>")
    lines.append(f"🕒 {datetime.now(timezone.utc):%Y-%m-%d %H:%M} UTC")
    return "\n".join(lines)


# ------------------------------------------------------------------- probe
async def probe_chat(bot: Bot, row: Any, force_owner: bool = False) -> Probe:
    p = Probe()
    chat_id: int = row["chat_id"]
    me = await bot.me()
    try:
        chat = await _api(bot.get_chat, chat_id)
        member = await _api(bot.get_chat_member, chat_id, me.id)
    except TelegramMigrateToChat as exc:
        p.migrated_to = exc.migrate_to_chat_id
        return p
    except TelegramForbiddenError as exc:
        p.hard.append(f"Bot was removed or blocked ({exc.message})")
        return p
    except TelegramBadRequest as exc:
        msg = (exc.message or "").lower()
        if "chat not found" in msg:
            p.hard.append("Chat not found - deleted, banned by Telegram, or no longer reachable by the bot")
        elif any(marker in msg for marker in LOST_ACCESS_MARKERS):
            p.hard.append(f"Access lost ({exc.message})")
        else:
            logger.warning("Unclassified BadRequest for %s: %s", chat_id, exc.message)
            p.transient = True
        return p
    except (TelegramNetworkError, TelegramServerError, asyncio.TimeoutError):
        p.transient = True
        return p
    except TelegramAPIError:
        logger.warning("API error probing %s", chat_id, exc_info=True)
        p.transient = True
        return p

    p.reachable = True
    p.title = chat.title or chat.full_name or str(chat_id)
    p.username = chat.username
    p.bot_status = status_of(member)
    is_channel = getattr(chat.type, "value", chat.type) == "channel"

    if p.bot_status == "kicked":
        p.hard.append("Bot was BANNED (kicked) from this chat")
    elif p.bot_status == "left":
        p.hard.append("Bot is no longer a member of this chat")
    elif p.bot_status == "restricted":
        p.soft.append("Bot has been RESTRICTED in this chat")
    elif is_channel and p.bot_status not in ("administrator", "creator"):
        p.soft.append("Bot is no longer an admin of this channel")
    elif is_channel and p.bot_status == "administrator":
        p.can_post = getattr(member, "can_post_messages", None)
        if p.can_post is False:
            p.soft.append("Bot lost permission to post in this channel")

    try:
        p.member_count = await _api(bot.get_chat_member_count, chat_id)
    except (TelegramAPIError, asyncio.TimeoutError):
        p.member_count = None

    last_owner_check: Optional[datetime] = row["owner_checked_at"]
    if force_owner or last_owner_check is None or (
        datetime.now(timezone.utc) - last_owner_check > timedelta(hours=OWNER_REFRESH_HOURS)
    ):
        try:
            admins = await _api(bot.get_chat_administrators, chat_id)
        except (TelegramAPIError, asyncio.TimeoutError):
            admins = None
        if admins is not None:
            p.owner_fetched = True
            for admin in admins:
                if status_of(admin) == "creator":
                    user = admin.user
                    p.owner = (user.id, user.full_name, user.username, bool(getattr(admin, "is_anonymous", False)))
                    break
            previous_id = row["owner_id"]
            if p.owner and previous_id and previous_id != p.owner[0]:
                p.events.append(f"Ownership changed: {row['owner_name'] or previous_id} → {p.owner[1]}")

    prev_name: Optional[str] = row["username"]
    if prev_name and not p.username:
        p.events.append(f"Public link REMOVED (was @{prev_name}) - possible takedown or hijack")
    elif prev_name and p.username and prev_name.lower() != p.username.lower():
        p.events.append(f"Username changed: @{prev_name} → @{p.username}")
    if row["title"] and row["title"] != p.title and row["last_checked_at"] is not None:
        p.events.append(f"Title changed: “{row['title']}” → “{p.title}”")
    prev_count: Optional[int] = row["member_count"]
    if prev_count and p.member_count is not None:
        drop = prev_count - p.member_count
        if drop >= MIN_MEMBER_DROP and drop * 100 >= prev_count * get_settings().drop_percent:
            p.events.append(
                f"Members dropped {prev_count} → {p.member_count} (-{drop * 100 // prev_count}%)"
            )
    return p


# ------------------------------------------------------------------- check
async def handle_migration(bot: Bot, old_id: int, new_id: int, title: str) -> None:
    await db.migrate_chat(old_id, new_id)
    await stats.refresh_tracked()
    await db.add_event(new_id, title, "migrated", f"{old_id} → {new_id}")
    await notify_admin(
        bot,
        alert_text("🔀", "UPGRADED TO SUPERGROUP", title, "group", new_id,
                   f"Chat id changed {old_id} → {new_id}. Still monitored under the new id."),
        new_id,
    )
    await check_chat(bot, new_id, immediate=True)


async def check_chat(
    bot: Bot, chat_id: int, *, immediate: bool = False, note: str = "", force_owner: bool = False
) -> str:
    """Probe one chat, update its state and alert on changes. Returns a one-line result."""
    row = await db.get_chat_row(chat_id)
    if row is None:
        return "Not tracked."
    probe = await probe_chat(bot, row, force_owner=force_owner)
    if probe.transient:
        return "⏳ Could not check right now (temporary Telegram error)."
    if probe.migrated_to is not None:
        await handle_migration(bot, chat_id, probe.migrated_to, row["title"])
        return "🔀 Upgraded to a supergroup - now tracked under the new id."

    settings = get_settings()
    title = probe.title or row["title"]
    kind: str = row["kind"]
    quiet = bool(row["muted"])
    problems = probe.hard + probe.soft
    result = "🟢 OK"

    if problems:
        text = "; ".join(problems)
        result = f"🚨 {text}"
        fails = row["fail_count"] + 1 if probe.hard else 0
        known = row["health"] == "problem"
        if probe.hard and not (immediate or known or fails >= CONFIRM_CHECKS):
            await db.set_fail_count(chat_id, fails)
            return f"⏳ Possible problem ({text}) - confirming on the next check."
        if not known:
            delivered = quiet or await notify_admin(
                bot, alert_text("🚨", "PROBLEM DETECTED", title, kind, chat_id, text, note), chat_id
            )
            await db.set_health(chat_id, "problem", text, fails, delivered and not quiet)
            await db.add_event(chat_id, title, "problem", text)
        else:
            last: Optional[datetime] = row["last_alert_at"]
            due = last is None or datetime.now(timezone.utc) - last >= timedelta(hours=settings.reminder_hours)
            changed = text != row["problem"]
            if (changed or due) and not quiet:
                headline = "PROBLEM CHANGED" if changed else "STILL UNRESOLVED"
                delivered = await notify_admin(
                    bot, alert_text("🚨", headline, title, kind, chat_id, text, note), chat_id
                )
                await db.set_health(chat_id, "problem", text, fails, delivered)
                if changed:
                    await db.add_event(chat_id, title, "problem", text)
            else:
                await db.set_health(chat_id, "problem", text, fails, False)
    elif row["health"] == "problem":
        previous = row["problem"]
        await db.set_health(chat_id, "ok", "", 0, False)
        await db.add_event(chat_id, title, "recovered", f"was: {previous}")
        if not quiet:
            await notify_admin(
                bot, alert_text("✅", "RECOVERED", title, kind, chat_id, f"Previously: {previous}", note), chat_id
            )
    elif row["fail_count"]:
        await db.set_fail_count(chat_id, 0)

    if probe.reachable:
        count = probe.member_count if probe.member_count is not None else row["member_count"]
        await db.save_snapshot(chat_id, title, probe.username, probe.bot_status, probe.can_post, count)
    if probe.owner_fetched:
        await db.save_owner(chat_id, probe.owner)
    for event in probe.events:
        await db.add_event(chat_id, title, "change", event)
        result += f"\n⚠️ {event}"
        if not quiet:
            await notify_admin(bot, alert_text("⚠️", "SUSPICIOUS CHANGE", title, kind, chat_id, event, note), chat_id)
    return result


async def check_all(bot: Bot) -> list[tuple[Any, str]]:
    """Manual full check (skips muted chats). Returns (row, result) pairs."""
    out: list[tuple[Any, str]] = []
    for row in await db.list_chats():
        if row["muted"]:
            continue
        try:
            result = await check_chat(bot, row["chat_id"], immediate=True)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Check failed for %s", row["chat_id"])
            result = "⚠️ internal error - see logs"
        out.append((row, result))
        await asyncio.sleep(CHECK_PAUSE)
    return out


# -------------------------------------------------------------------- loop
_task: Optional["asyncio.Task[None]"] = None


async def monitor_loop(bot: Bot) -> None:
    interval = get_settings().check_interval
    await asyncio.sleep(FIRST_CYCLE_DELAY)
    while True:
        try:
            await stats.refresh_tracked()
            for row in await db.list_chats():
                if row["muted"]:
                    continue
                try:
                    await check_chat(bot, row["chat_id"])
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.exception("Check failed for %s", row["chat_id"])
                await asyncio.sleep(CHECK_PAUSE)
            await db.cleanup_events(EVENT_RETENTION_DAYS)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Monitor cycle failed")
        await asyncio.sleep(interval)


def start_monitor(bot: Bot) -> None:
    global _task
    _task = asyncio.create_task(monitor_loop(bot), name="monitor")


async def stop_monitor() -> None:
    if _task is not None and not _task.done():
        _task.cancel()
        await asyncio.gather(_task, return_exceptions=True)
