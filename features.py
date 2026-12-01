"""Admin interface + Telegram event handlers for StrikeWatchBot."""
from __future__ import annotations

import logging
import re
import time
from typing import Any, Optional, Union

from aiogram import Bot, F, Router
from aiogram.enums import ChatType, ContentType
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    BotCommand,
    CallbackQuery,
    ChatMemberUpdated,
    InlineKeyboardMarkup,
    Message,
    MessageOriginChannel,
    MessageOriginChat,
)

import compute
import db
import monitor
import stats
from config import get_settings
from panels import panel_router
from ui import (
    MENU_ROW,
    IsAdmin,
    age_lines,
    cb_int,
    chat_icon,
    chat_kind,
    esc,
    fmt_when,
    is_admin_id,
    kb,
    label,
    nav_row,
    owner_line,
    paginate,
    show,
)

logger = logging.getLogger(__name__)

PAGE_SIZE = 8
EVENT_LINES = 15
CHECK_ALL_MAX_LINES = 40
START_TIME = time.monotonic()
EVENT_ICONS = {
    "problem": "🚨", "recovered": "✅", "change": "⚠️", "migrated": "🔀", "added": "➕", "removed": "➖",
}


HELP = (
    "🛡 <b>StrikeWatch</b>\n\n"
    "Add me to your groups, or as an <b>admin</b> to your channels, and I watch them 24/7. "
    "I alert you here the moment a chat is banned, deleted or made unreachable, I am removed, banned "
    "or demoted, its public link disappears, or its members suddenly drop.\n\n"
    "I never post anything inside your chats.\n"
    "I can also publish posts to your chats, rank them by joins/leaves/posts and show who owns what.\n"
    "/start – menu • /check – check everything now • /status – info • /cancel – abort input"
)


class AddChat(StatesGroup):
    waiting = State()


# ------------------------------------------------------------------ routers
router = Router(name="strikewatch")            # private chat with the admin
router.message.filter(F.chat.type == ChatType.PRIVATE)
admin_router = Router(name="admin")
fallback_router = Router(name="fallback")
admin_router.message.filter(IsAdmin())          # every admin handler is admin-only
admin_router.callback_query.filter(IsAdmin())
router.include_routers(admin_router, panel_router, fallback_router)

chat_router = Router(name="chats")             # events coming from groups / channels


# ------------------------------------------------------------------ helpers
def fmt_uptime(seconds: float) -> str:
    days, rest = divmod(int(seconds), 86400)
    hours, rest = divmod(rest, 3600)
    return f"{days}d {hours}h {rest // 60}m"


async def resolve_chat(message: Message, bot: Bot) -> Optional[tuple[int, str, str, Optional[str]]]:
    """Forwarded message, numeric id or @username -> (chat_id, title, kind, username)."""
    origin = message.forward_origin
    chat: Any = None
    if isinstance(origin, MessageOriginChannel):
        chat = origin.chat
    elif isinstance(origin, MessageOriginChat):
        chat = origin.sender_chat
    elif origin is not None:
        return None
    ref = (message.text or "").strip()
    try:
        if chat is not None:
            chat = await bot.get_chat(chat.id)
        elif re.fullmatch(r"-?\d+", ref):
            chat = await bot.get_chat(int(ref))
        elif re.fullmatch(r"@?[A-Za-z][A-Za-z0-9_]{3,}", ref):
            chat = await bot.get_chat(ref if ref.startswith("@") else "@" + ref)
        else:
            return None
    except TelegramAPIError:
        return None
    return chat.id, chat.title or chat.full_name or str(chat.id), chat_kind(chat.type), chat.username


# --------------------------------------------------------------------- menu
async def menu_for() -> tuple[str, InlineKeyboardMarkup]:
    chats = await db.list_chats()
    bad = sum(1 for c in chats if c["health"] == "problem" and not c["muted"])
    muted = sum(1 for c in chats if c["muted"])
    good = len(chats) - bad - muted
    summary = f"👁 Watching <b>{len(chats)}</b> chat(s): 🟢 {good} • 🚨 {bad} • 🔕 {muted}"
    rows = [
        [("📋 Chats", "c:list:0"), (f"🚨 Problems ({bad})", "c:bad:0")],
        [("📣 Send post", "sp:start"), ("🏆 Rank", "rk")],
        [("👑 Ownership", "ow:0"), ("🔎 Check all now", "chk:all")],
        [("➕ Add chat", "c:add"), ("🧾 Recent events", "ev")],
        [("💻 Neon usage", "cu"), ("📊 Status", "st")],
    ]
    return f"{HELP}\n\n{summary}", kb(rows)


@admin_router.message(Command("start"))
async def cmd_start(message: Message, state: FSMContext) -> None:
    await state.clear()
    text, markup = await menu_for()
    await message.answer(text, reply_markup=markup)


@admin_router.message(Command("help"))
async def cmd_help(message: Message) -> None:
    text, markup = await menu_for()
    await message.answer(text, reply_markup=markup)


@admin_router.message(Command("cancel"))
async def cmd_cancel(message: Message, state: FSMContext) -> None:
    current = await state.get_state()
    await state.clear()
    await message.answer("✖️ Cancelled." if current else "Nothing to cancel.", reply_markup=kb([MENU_ROW]))


@admin_router.callback_query(F.data == "noop")
async def cb_noop(cb: CallbackQuery) -> None:
    await cb.answer()


@admin_router.callback_query(F.data == "m:main")
async def cb_main(cb: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    text, markup = await menu_for()
    await show(cb, text, markup)


# ------------------------------------------------------------------- status
async def status_text() -> str:
    s = get_settings()
    chats = await db.list_chats()
    bad = [c for c in chats if c["health"] == "problem"]
    text = (
        "📊 <b>Status</b>\n"
        f"👁 Chats: {len(chats)} • 🚨 in problem: {len(bad)} • 🔕 muted: {sum(1 for c in chats if c['muted'])}\n"
        f"⏱ Full check every {s.check_interval // 60} min {s.check_interval % 60}s • "
        f"member-drop alert ≥ {s.drop_percent}% • reminder every {s.reminder_hours} h\n"
        f"🟢 Uptime {fmt_uptime(time.monotonic() - START_TIME)}"
    )
    text += compute.summary_line()
    for c in bad[:10]:
        text += f"\n🚨 {esc(c['title'])}: {esc(c['problem'])}"
    return text


@admin_router.message(Command("status"))
async def cmd_status(message: Message) -> None:
    await message.answer(await status_text(), reply_markup=kb([MENU_ROW]))


@admin_router.callback_query(F.data == "st")
async def cb_status(cb: CallbackQuery) -> None:
    await show(cb, await status_text(), kb([[("🔄 Refresh", "st")], MENU_ROW]))


# ------------------------------------------------------------- manual check
async def run_check_all(bot: Bot) -> str:
    results = await monitor.check_all(bot)
    if not results:
        return "📋 Nothing to check - no (unmuted) chats yet."
    problems = sum(1 for _, r in results if r.startswith("🚨"))
    lines = [f"🔎 <b>Checked {len(results)} chat(s)</b> • 🚨 {problems} with problems"]
    for row, result in results[:CHECK_ALL_MAX_LINES]:
        lines.append(f"• {esc(label(row['title'], 30))}: {esc(result.splitlines()[0])}")
    if len(results) > CHECK_ALL_MAX_LINES:
        lines.append(f"… and {len(results) - CHECK_ALL_MAX_LINES} more")
    return "\n".join(lines)


@admin_router.message(Command("check"))
async def cmd_check(message: Message, bot: Bot) -> None:
    await message.answer("🔎 Checking all chats…")
    await message.answer(await run_check_all(bot), reply_markup=kb([MENU_ROW]))


@admin_router.callback_query(F.data == "chk:all")
async def cb_check_all(cb: CallbackQuery, bot: Bot) -> None:
    await cb.answer("Checking…")
    await show(cb, "🔎 Checking all chats…")
    await show(cb, await run_check_all(bot), kb([[("🔄 Again", "chk:all")], MENU_ROW]))


# -------------------------------------------------------------------- chats
async def render_chat_list(cb: CallbackQuery, page: int, only_bad: bool) -> None:
    chats = [c for c in await db.list_chats() if c["health"] == "problem" or not only_bad]
    chunk, page, pages = paginate(chats, page, PAGE_SIZE)
    rows = [[(label(f"{chat_icon(c)} {c['title']}"), f"c:o:{c['chat_id']}")] for c in chunk]
    nav = nav_row("c:bad" if only_bad else "c:list", page, pages)
    if nav:
        rows.append(nav)
    if not only_bad:
        rows.append([("➕ Add chat", "c:add")])
    rows.append(MENU_ROW)
    title = "🚨 <b>Chats with problems</b>" if only_bad else "📋 <b>Monitored chats</b>"
    body = ""
    if not chats:
        body = "\n\nNo problems right now. 🎉" if only_bad else "\n\nNone yet. Add me to a group or channel."
    await show(cb, f"{title}{body}", kb(rows))


@admin_router.callback_query(F.data.startswith("c:list:"))
async def cb_chat_list(cb: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await render_chat_list(cb, cb_int(cb.data, 2), only_bad=False)


@admin_router.callback_query(F.data.startswith("c:bad:"))
async def cb_chat_bad(cb: CallbackQuery) -> None:
    await render_chat_list(cb, cb_int(cb.data, 2), only_bad=True)


async def render_chat(target: Union[Message, CallbackQuery], chat_id: int) -> None:
    c = await db.get_chat_row(chat_id)
    if c is None:
        await show(target, "Chat not found.", kb([[("⬅️ Back", "c:list:0")], MENU_ROW]))
        return
    link = f"@{esc(c['username'])}" if c["username"] else "— private —"
    state = f"🚨 {esc(c['problem'])}" if c["health"] == "problem" else "🟢 healthy"
    if c["muted"]:
        state += " • 🔕 muted"
    members = c["member_count"] if c["member_count"] is not None else "?"
    text = (
        f"{chat_icon(c)} <b>{esc(c['title'])}</b>\n"
        f"Type: {c['kind']} • id <code>{c['chat_id']}</code>\n"
        f"Link: {link} • 👥 {members}\n"
        f"Bot role: {esc(c['bot_status'] or '?')}"
        + (" • can post" if c["can_post"] else (" • cannot post" if c["can_post"] is False else ""))
        + f"\nState: {state}\n🕒 Last check: {fmt_when(c['last_checked_at'])}\n"
        + owner_line(c) + "\n" + "\n".join(age_lines(c))
    )
    rows = [
        [("🔎 Check now", f"c:chk:{chat_id}"), ("🔔 Unmute" if c["muted"] else "🔕 Mute", f"c:mute:{chat_id}")],
        [("📣 Send a post here", f"sp:one:{chat_id}"), ("🗑 Stop monitoring", f"c:del:{chat_id}")],
        [("⬅️ Back", "c:list:0"), MENU_ROW[0]],
    ]
    await show(target, text, kb(rows))


@admin_router.callback_query(F.data.startswith("c:o:"))
async def cb_chat_open(cb: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await render_chat(cb, cb_int(cb.data, 2))


@admin_router.callback_query(F.data.startswith("c:chk:"))
async def cb_chat_check(cb: CallbackQuery, bot: Bot) -> None:
    chat_id = cb_int(cb.data, 2)
    result = await monitor.check_chat(bot, chat_id, immediate=True)
    await cb.answer(result.splitlines()[0][:190], show_alert=True)
    await render_chat(cb, chat_id)


@admin_router.callback_query(F.data.startswith("c:mute:"))
async def cb_chat_mute(cb: CallbackQuery) -> None:
    chat_id = cb_int(cb.data, 2)
    value = await db.toggle_muted(chat_id)
    await cb.answer("Muted - no alerts for this chat" if value else "Alerts on again")
    await render_chat(cb, chat_id)


@admin_router.callback_query(F.data.startswith("c:del:"))
async def cb_chat_delete(cb: CallbackQuery) -> None:
    chat_id = cb_int(cb.data, 2)
    c = await db.get_chat_row(chat_id)
    if c is None:
        await cb.answer("Not found.", show_alert=True)
        return
    await show(
        cb,
        f"🗑 Stop monitoring <b>{esc(c['title'])}</b>? Its history stays in the event log.",
        kb([[("✅ Yes, remove", f"c:delok:{chat_id}"), ("✖️ No", f"c:o:{chat_id}")]]),
    )


@admin_router.callback_query(F.data.startswith("c:delok:"))
async def cb_chat_delete_ok(cb: CallbackQuery) -> None:
    chat_id = cb_int(cb.data, 2)
    c = await db.get_chat_row(chat_id)
    if c is not None:
        await db.remove_chat(chat_id)
        await db.add_event(chat_id, c["title"], "removed", "Stopped monitoring (admin)")
        await stats.refresh_tracked()
    await cb.answer("Removed")
    await render_chat_list(cb, 0, only_bad=False)


# ------------------------------------------------------------- add manually
@admin_router.callback_query(F.data == "c:add")
async def cb_chat_add_prompt(cb: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await state.set_state(AddChat.waiting)
    await show(
        cb,
        "➕ Send the chat to monitor:\n"
        "• <b>Forward</b> any message from the channel/group, or\n"
        "• its <b>@username</b> or numeric <b>chat ID</b>.\n\n"
        "The bot must already be a member (groups) or an admin (channels).\n/cancel to abort.",
        kb([MENU_ROW]),
    )


async def register_chat(bot: Bot, chat_id: int, title: str, kind: str, username: Optional[str]) -> str:
    created = await db.upsert_chat(chat_id, title, kind, username)
    if created:
        await db.add_event(chat_id, title, "added", f"Now monitored ({kind})")
    await stats.refresh_tracked()
    return await monitor.check_chat(bot, chat_id, immediate=True)


@admin_router.message(StateFilter(AddChat.waiting))
async def on_chat_input(message: Message, state: FSMContext, bot: Bot) -> None:
    found = await resolve_chat(message, bot)
    if found is None:
        await message.answer(
            "❌ I could not find that chat. Forward a message from it, or send its @username / ID. "
            "The bot must already be in the chat."
        )
        return
    chat_id, title, kind, username = found
    if kind == "user":
        await message.answer("❌ Only groups and channels can be monitored.")
        return
    await state.clear()
    result = await register_chat(bot, chat_id, title, kind, username)
    await message.answer(
        f"✅ Monitoring <b>{esc(title)}</b> ({kind}).\n{esc(result)}",
        reply_markup=kb([[("📋 Chats", "c:list:0")], MENU_ROW]),
    )


# ------------------------------------------------------------------- events
@admin_router.callback_query(F.data == "ev")
async def cb_events(cb: CallbackQuery) -> None:
    events = await db.recent_events(EVENT_LINES)
    if not events:
        await show(cb, "🧾 No events yet.", kb([MENU_ROW]))
        return
    lines = ["🧾 <b>Recent events</b>"]
    for e in events:
        icon = EVENT_ICONS.get(e["kind"], "•")
        lines.append(f"{icon} {e['created_at']:%d %b %H:%M} • <b>{esc(label(e['title'], 28))}</b>: {esc(e['detail'])}")
    await show(cb, "\n".join(lines), kb([[("🔄 Refresh", "ev")], MENU_ROW]))


# ------------------------------------------------ bot added / removed / changed
@chat_router.my_chat_member()
async def on_my_chat_member(event: ChatMemberUpdated, bot: Bot) -> None:
    """Instant signal: the bot's own role in a group/channel changed."""
    chat = event.chat
    if chat.type == ChatType.PRIVATE:
        return
    new = monitor.status_of(event.new_chat_member)
    kind = chat_kind(chat.type)
    title = chat.title or str(chat.id)
    who = event.from_user
    by = f" by {who.full_name}" if who else ""
    row = await db.get_chat_row(chat.id)
    if row is not None:
        await monitor.check_chat(bot, chat.id, immediate=True, note=f"Telegram reported a role change{by}.")
        return
    if new not in ("administrator", "member") or (new == "member" and kind == "channel"):
        return
    if who is not None and is_admin_id(who.id):  # the admin added the bot: start monitoring right away
        result = await register_chat(bot, chat.id, title, kind, chat.username)
        await monitor.notify_admin(
            bot, f"➕ Now monitoring <b>{esc(title)}</b> ({kind}, <code>{chat.id}</code>).\n{esc(result)}", chat.id
        )
        return
    try:
        await bot.send_message(
            get_settings().admin_id,
            f"🔔 I was added{esc(by)} to the {kind} <b>{esc(title)}</b> (<code>{chat.id}</code>).\nMonitor it?",
            reply_markup=kb([[("✅ Monitor", f"cd:add:{chat.id}"), ("🙈 Ignore", f"cd:ign:{chat.id}")]]),
        )
    except TelegramAPIError:
        logger.warning("Could not ask the admin about chat %s", chat.id, exc_info=True)


@chat_router.message(F.migrate_to_chat_id)
async def on_migrated(message: Message, bot: Bot) -> None:
    """A group was upgraded to a supergroup (new chat id)."""
    old_id, new_id = message.chat.id, message.migrate_to_chat_id
    row = await db.get_chat_row(old_id)
    if row is not None and new_id is not None:
        await monitor.handle_migration(bot, old_id, new_id, row["title"])


@admin_router.callback_query(F.data.startswith("cd:add:"))
async def cb_chat_add(cb: CallbackQuery, bot: Bot) -> None:
    try:
        chat = await bot.get_chat(cb_int(cb.data, 2))
    except TelegramAPIError:
        await cb.answer("I can no longer see that chat.", show_alert=True)
        return
    result = await register_chat(bot, chat.id, chat.title or str(chat.id), chat_kind(chat.type), chat.username)
    await show(
        cb, f"✅ Monitoring <b>{esc(chat.title or str(chat.id))}</b>.\n{esc(result)}",
        kb([[("📋 Chats", "c:list:0")], MENU_ROW]),
    )


@admin_router.callback_query(F.data.startswith("cd:ign:"))
async def cb_chat_ignore(cb: CallbackQuery) -> None:
    await show(cb, "🙈 Ignored.")


# ------------------------------------------------- joins / leaves / post counting
COUNTABLE = {
    ContentType.TEXT, ContentType.PHOTO, ContentType.VIDEO, ContentType.ANIMATION, ContentType.AUDIO,
    ContentType.VOICE, ContentType.DOCUMENT, ContentType.STICKER, ContentType.VIDEO_NOTE, ContentType.POLL,
    ContentType.LOCATION, ContentType.CONTACT, ContentType.DICE, ContentType.VENUE,
}


def is_in_chat(member: Any) -> bool:
    status = monitor.status_of(member)
    return status in ("creator", "administrator", "member") or (
        status == "restricted" and bool(getattr(member, "is_member", False))
    )


@chat_router.chat_member()
async def on_chat_member(event: ChatMemberUpdated) -> None:
    """Someone joined or left (needs the bot to be an admin)."""
    was, now = is_in_chat(event.old_chat_member), is_in_chat(event.new_chat_member)
    user_id = event.new_chat_member.user.id
    if now and not was:
        stats.record_member_change(event.chat.id, user_id, "joins")
    elif was and not now:
        stats.record_member_change(event.chat.id, user_id, "leaves")


@chat_router.message()
async def on_group_message(message: Message) -> None:
    """Group messages: join/leave service messages (fallback) and a post counter."""
    if message.new_chat_members:
        for user in message.new_chat_members:
            stats.record_member_change(message.chat.id, user.id, "joins")
    elif message.left_chat_member:
        stats.record_member_change(message.chat.id, message.left_chat_member.id, "leaves")
    elif message.content_type in COUNTABLE:
        stats.record(message.chat.id, "posts")


@chat_router.channel_post()
async def on_channel_post(message: Message) -> None:
    if message.content_type in COUNTABLE:
        stats.record(message.chat.id, "posts")


# ----------------------------------------------------------------- fallback
@fallback_router.message(Command("start"))
async def on_stranger(message: Message) -> None:
    await message.answer("⛔ This is a private monitoring bot.")


@fallback_router.callback_query()
async def on_denied(cb: CallbackQuery) -> None:
    await cb.answer("Not allowed.", show_alert=True)


# ------------------------------------------------------------ lifecycle hooks
async def on_startup(bot: Bot) -> None:
    await bot.set_my_commands([
        BotCommand(command="start", description="Open the menu"),
        BotCommand(command="check", description="Check all chats now"),
        BotCommand(command="status", description="Status and problems"),
        BotCommand(command="compute", description="Neon compute hours used"),
        BotCommand(command="cancel", description="Cancel current input"),
    ])
    await stats.refresh_tracked()
    stats.start()
    await compute.start(bot)
    monitor.start_monitor(bot)
    chats = await db.list_chats()
    bad = sum(1 for c in chats if c["health"] == "problem")
    await monitor.notify_admin(
        bot, f"🟢 <b>StrikeWatch started</b> - watching {len(chats)} chat(s), {bad} currently in problem."
    )
    logger.info("Monitor started")


async def on_shutdown(bot: Bot) -> None:
    await monitor.stop_monitor()
    await compute.stop()
    await stats.stop()
    try:
        await monitor.notify_admin(bot, "🔴 <b>StrikeWatch stopped</b> - monitoring is paused until it restarts.")
    except Exception:
        logger.warning("Could not post the shutdown notice", exc_info=True)
