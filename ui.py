"""Shared UI helpers: keyboards, pagination, formatting, admin filter."""
from __future__ import annotations

import html
from datetime import datetime, timezone
from typing import Any, Optional, Union

from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import BaseFilter
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    TelegramObject,
)

from config import get_settings

MAX_TEXT = 4000
BTN_LABEL_MAX = 40

esc = html.escape
MENU_ROW = [("🏠 Menu", "m:main")]


def is_admin_id(user_id: int) -> bool:
    return user_id == get_settings().admin_id


class IsAdmin(BaseFilter):
    async def __call__(self, event: TelegramObject) -> bool:
        user = getattr(event, "from_user", None)
        return user is not None and is_admin_id(user.id)


def label(text: str, limit: int = BTN_LABEL_MAX) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def kb(rows: list[list[tuple[str, str]]]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text=t, callback_data=d) for t, d in row] for row in rows]
    )


def paginate(items: list[Any], page: int, size: int) -> tuple[list[Any], int, int]:
    pages = max(1, (len(items) + size - 1) // size)
    page = min(max(page, 0), pages - 1)
    return items[page * size : (page + 1) * size], page, pages


def nav_row(prefix: str, page: int, pages: int) -> list[tuple[str, str]]:
    if pages <= 1:
        return []
    row = []
    if page > 0:
        row.append(("⬅️", f"{prefix}:{page - 1}"))
    row.append((f"{page + 1}/{pages}", "noop"))
    if page < pages - 1:
        row.append(("➡️", f"{prefix}:{page + 1}"))
    return row


def cb_int(data: Optional[str], index: int, default: int = 0) -> int:
    try:
        return int((data or "").split(":")[index])
    except (IndexError, ValueError):
        return default


async def show(target: Union[Message, CallbackQuery], text: str, markup: Optional[InlineKeyboardMarkup] = None) -> None:
    """Edit the callback's message in place, or answer a plain message."""
    text = text[:MAX_TEXT]
    if isinstance(target, CallbackQuery):
        message = target.message
        try:
            if isinstance(message, Message):
                try:
                    await message.edit_text(text, reply_markup=markup)
                except TelegramBadRequest as exc:
                    if "message is not modified" not in str(exc):
                        await message.answer(text, reply_markup=markup)
        finally:
            try:
                await target.answer()
            except TelegramBadRequest:
                pass
    else:
        await target.answer(text, reply_markup=markup)


def chat_kind(chat_type: Any) -> str:
    value = getattr(chat_type, "value", chat_type)
    if value == "channel":
        return "channel"
    if value in ("group", "supergroup"):
        return "group"
    return "user"


def chat_icon(row: Any) -> str:
    if row["muted"]:
        return "🔕"
    return "🚨" if row["health"] == "problem" else "🟢"


def fmt_when(value: Optional[datetime]) -> str:
    return value.strftime("%d %b %H:%M UTC") if value else "never"


def fmt_age(since: Optional[datetime]) -> str:
    """'2y 3m', '45d', '5h' ..."""
    if since is None:
        return "?"
    delta = datetime.now(timezone.utc) - since
    days = max(delta.days, 0)
    if days >= 365:
        return f"{days // 365}y {(days % 365) // 30}m"
    if days >= 30:
        return f"{days // 30}m {days % 30}d"
    if days >= 1:
        return f"{days}d"
    return f"{max(delta.seconds // 3600, 0)}h"


def owner_line(c: Any) -> str:
    if not c["owner_id"]:
        return "👤 Owner: unknown yet (needs the bot to be admin, or a refresh)"
    name = esc(c["owner_name"] or "Unknown")
    link = f'<a href="tg://user?id={c["owner_id"]}">{name}</a>'
    uname = f" (@{esc(c['owner_username'])})" if c["owner_username"] else " (no username)"
    anon = " • anonymous admin" if c["owner_anonymous"] else ""
    return f"👤 Owner: {link}{uname} • id <code>{c['owner_id']}</code>{anon}"


def age_lines(c: Any) -> list[str]:
    lines = [f"🗓 Monitored since {c['added_at']:%d %b %Y} ({fmt_age(c['added_at'])})"]
    if c["first_post_at"]:
        lines.append(f"🕰 Oldest early post {c['first_post_at']:%d %b %Y} (chat is at least {fmt_age(c['first_post_at'])} old)")
    else:
        lines.append("🕰 Chat age: not probed yet")
    return lines
