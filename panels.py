"""Admin panels: send posts through the bot, rank chats by statistics, show ownership."""
from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime, timedelta, timezone

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message

import compute
import db
import monitor
import ownership
import publisher
import stats
from config import get_settings
from ui import (
    MENU_ROW,
    IsAdmin,
    age_lines,
    cb_int,
    chat_icon,
    esc,
    kb,
    label,
    nav_row,
    owner_line,
    paginate,
    show,
)

logger = logging.getLogger(__name__)

panel_router = Router(name="panels")
panel_router.message.filter(IsAdmin())
panel_router.callback_query.filter(IsAdmin())

PICK_PAGE = 8
RANK_PAGE = 10
OWNER_PAGE = 5
STATUS_DELAY = 1.2        # wait for the admin to finish sending (albums) before showing the draft
MAX_DRAFT = 100           # copyMessages limit
PROBE_BATCH = 15          # chats probed per button press
PROBE_RETRY_DAYS = 7
MAX_FAILED_LINES = 15
MEDALS = {1: "🥇", 2: "🥈", 3: "🥉"}


# =================================================================== SEND POST
class Compose(StatesGroup):
    pick = State()
    draft = State()


_draft_lock = asyncio.Lock()
_status_gen = 0


async def _picker(target: Message | CallbackQuery, state: FSMContext, page: int) -> None:
    data = await state.get_data()
    selected = set(data.get("sel", []))
    chats = await db.list_chats()
    if not chats:
        await show(target, "📣 No monitored chats yet. Add the bot to a group or channel first.", kb([MENU_ROW]))
        return
    chunk, page, pages = paginate(chats, page, PICK_PAGE)
    rows = [
        [(label(f"{'✅' if c['chat_id'] in selected else '⬜'} {chat_icon(c)} {c['title']}"), f"sp:t:{c['chat_id']}:{page}")]
        for c in chunk
    ]
    nav = nav_row("sp:pg", page, pages)
    if nav:
        rows.append(nav)
    rows.append([("☑️ Select all", f"sp:all:{page}"), ("⬜ Clear", f"sp:none:{page}")])
    rows.append([(f"➡️ Continue ({len(selected)} selected)", "sp:ok")])
    rows.append([("✖️ Cancel", "m:main")])
    await show(target, "📣 <b>Send a post</b>\nStep 1/2 - choose the destinations:", kb(rows))


@panel_router.callback_query(F.data == "sp:start")
async def cb_send_start(cb: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await state.set_state(Compose.pick)
    await state.update_data(sel=[], silent=False, msg_ids=[], status_id=None)
    await _picker(cb, state, 0)


@panel_router.callback_query(F.data.startswith("sp:pg:"))
async def cb_picker_page(cb: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(Compose.pick)
    await _picker(cb, state, cb_int(cb.data, 2))


@panel_router.callback_query(F.data.startswith("sp:t:"))
async def cb_picker_toggle(cb: CallbackQuery, state: FSMContext) -> None:
    chat_id, page = cb_int(cb.data, 2), cb_int(cb.data, 3)
    selected = set((await state.get_data()).get("sel", []))
    selected.symmetric_difference_update({chat_id})
    await state.update_data(sel=list(selected))
    await _picker(cb, state, page)


@panel_router.callback_query(F.data.startswith("sp:all:"))
async def cb_picker_all(cb: CallbackQuery, state: FSMContext) -> None:
    await state.update_data(sel=[c["chat_id"] for c in await db.list_chats()])
    await _picker(cb, state, cb_int(cb.data, 2))


@panel_router.callback_query(F.data.startswith("sp:none:"))
async def cb_picker_none(cb: CallbackQuery, state: FSMContext) -> None:
    await state.update_data(sel=[])
    await _picker(cb, state, cb_int(cb.data, 2))


async def _ask_for_content(cb: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(Compose.draft)
    await state.update_data(msg_ids=[], status_id=None)
    count = len((await state.get_data()).get("sel", []))
    await show(
        cb,
        f"📣 <b>Send a post</b> → {count} chat(s)\nStep 2/2 - now send me the post: text, photo, video, "
        "GIF, file, voice, poll… (several messages or an album are fine). Formatting and captions are kept.",
        kb([[("⬅️ Change chats", "sp:pg:0"), ("✖️ Cancel", "m:main")]]),
    )


@panel_router.callback_query(F.data == "sp:ok")
async def cb_picker_continue(cb: CallbackQuery, state: FSMContext) -> None:
    if not (await state.get_data()).get("sel"):
        await cb.answer("Select at least one chat.", show_alert=True)
        return
    await _ask_for_content(cb, state)


@panel_router.callback_query(F.data.startswith("sp:one:"))
async def cb_send_one(cb: CallbackQuery, state: FSMContext) -> None:
    """Shortcut from a chat's detail page."""
    await state.clear()
    await state.update_data(sel=[cb_int(cb.data, 2)], silent=False)
    await _ask_for_content(cb, state)


async def _draft_view(state: FSMContext):
    data = await state.get_data()
    count = len(set(data.get("msg_ids", [])))
    dests = len(data.get("sel", []))
    silent = bool(data.get("silent"))
    text = (
        f"📝 <b>Draft</b>: {count} message(s) → {dests} chat(s)\n"
        f"Mode: {'🔕 silent' if silent else '🔔 with notification'}\n\n"
        "Send more messages to add them, or press Send."
    )
    rows = [
        [(f"✅ Send now ({dests} chats)", "sp:go")],
        [("🔔 Turn notifications on" if silent else "🔕 Send silently", "sp:sil"), ("🗑 Clear draft", "sp:clr")],
        [("⬅️ Chats", "sp:pg:0"), ("✖️ Cancel", "m:main")],
    ]
    return text, kb(rows)


async def _post_status(bot: Bot, chat_id: int, state: FSMContext, gen: int) -> None:
    await asyncio.sleep(STATUS_DELAY)
    if gen != _status_gen:
        return  # a newer message arrived; that one will show the status
    async with _draft_lock:
        if await state.get_state() != Compose.draft.state:
            return
        old = (await state.get_data()).get("status_id")
        if old:
            try:
                await bot.delete_message(chat_id, old)
            except TelegramAPIError:
                pass
        text, markup = await _draft_view(state)
        sent = await bot.send_message(chat_id, text, reply_markup=markup)
        await state.update_data(status_id=sent.message_id)


@panel_router.message(StateFilter(Compose.draft), ~F.text.startswith("/"))
async def on_draft_message(message: Message, state: FSMContext, bot: Bot) -> None:
    global _status_gen
    async with _draft_lock:
        ids = list((await state.get_data()).get("msg_ids", []))
        if len(ids) >= MAX_DRAFT:
            return
        ids.append(message.message_id)
        await state.update_data(msg_ids=ids)
    _status_gen += 1
    asyncio.create_task(_post_status(bot, message.chat.id, state, _status_gen))


@panel_router.callback_query(F.data == "sp:sil")
async def cb_toggle_silent(cb: CallbackQuery, state: FSMContext) -> None:
    await state.update_data(silent=not (await state.get_data()).get("silent"))
    text, markup = await _draft_view(state)
    await show(cb, text, markup)


@panel_router.callback_query(F.data == "sp:clr")
async def cb_clear_draft(cb: CallbackQuery, state: FSMContext) -> None:
    await state.update_data(msg_ids=[], status_id=None)
    await _ask_for_content(cb, state)


@panel_router.callback_query(F.data == "sp:go")
async def cb_send(cb: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    async with _draft_lock:
        data = await state.get_data()
        message_ids = sorted(set(data.get("msg_ids", [])))
        selected = list(data.get("sel", []))
        silent = bool(data.get("silent"))
        if not message_ids:
            await cb.answer("Send me at least one message first.", show_alert=True)
            return
        await state.clear()  # also prevents a double-press from sending twice
    chats = {c["chat_id"]: c for c in await db.list_chats()}
    targets = [(cid, chats[cid]["title"]) for cid in selected if cid in chats]
    if not targets:
        await show(cb, "❌ None of the selected chats is monitored any more.", kb([MENU_ROW]))
        return
    await cb.answer("Sending…")
    total = len(targets)
    await show(cb, f"📤 Sending to {total} chat(s)… 0/{total}")

    async def progress(done: int) -> None:
        if done < total and done % 4 == 0 and isinstance(cb.message, Message):
            try:
                await cb.message.edit_text(f"📤 Sending… {done}/{total}")
            except TelegramAPIError:
                pass

    ok, failed = await publisher.broadcast(bot, get_settings().admin_id, targets, message_ids, silent, progress)
    lines = [f"📣 <b>Post sent</b> - ✅ {len(ok)}/{total} chat(s), {len(message_ids)} message(s)"]
    if failed:
        lines.append("\n❌ <b>Failed:</b>")
        lines += [f"• {esc(label(t, 30))}: {esc(r)}" for t, r in failed[:MAX_FAILED_LINES]]
        if len(failed) > MAX_FAILED_LINES:
            lines.append(f"… and {len(failed) - MAX_FAILED_LINES} more")
    await show(cb, "\n".join(lines), kb([[("📣 Send another", "sp:start")], MENU_ROW]))


# ======================================================================= RANK
@panel_router.callback_query(F.data == "rk")
async def cb_rank_menu(cb: CallbackQuery) -> None:
    rows = [[(name, f"rk:{key}:t:0")] for key, (name, _) in stats.METRICS.items()]
    rows.append(MENU_ROW)
    await show(
        cb,
        "🏆 <b>Ranking</b>\nRank all monitored chats by joins, leaves, posts or net growth - "
        "by today's numbers (UTC day) or by the total since monitoring began.",
        kb(rows),
    )


def _fmt_num(metric: str, value: int) -> str:
    return f"{value:+,d}" if metric == "n" else f"{value:,d}"


@panel_router.callback_query(F.data.startswith("rk:"))
async def cb_rank(cb: CallbackQuery) -> None:
    parts = (cb.data or "").split(":")
    if len(parts) != 4 or parts[1] not in stats.METRICS or parts[2] not in ("d", "t"):
        await cb.answer()
        return
    metric, sort, page = parts[1], parts[2], cb_int(cb.data, 3)
    name = stats.METRICS[metric][0]
    ranked = await stats.ranking(metric, sort)
    chunk, page, pages = paginate(ranked, page, RANK_PAGE)
    lines = [
        f"🏆 <b>Ranking - {name}</b>",
        f"Sorted by <b>{'today (UTC day)' if sort == 'd' else 'total since monitoring began'}</b>",
        "",
    ]
    if not ranked:
        lines.append("No chats yet.")
    for position, r in enumerate(chunk, page * RANK_PAGE + 1):
        mark = MEDALS.get(position, f"{position}.")
        members = f" • 👥 {r['members']:,d}" if r["members"] is not None else ""
        per_day = f"{r['per_day']:+.1f}" if metric == "n" else f"{r['per_day']:.1f}"
        lines.append(
            f"{mark} <b>{esc(label(r['title'], 32))}</b> ({r['kind']})\n"
            f"     today <b>{_fmt_num(metric, r['today'])}</b> • total <b>{_fmt_num(metric, r['total'])}</b> • "
            f"≈{per_day}/day{members}"
        )
    lines.append(
        "\n<i>Counts start when a chat was added. Joins/leaves need the bot to be an admin; "
        "group posts need admin rights or privacy mode off.</i>"
    )
    flip = "d" if sort == "t" else "t"
    rows = [[(f"🔀 Sort by {'today' if flip == 'd' else 'total'}", f"rk:{metric}:{flip}:0")]]
    rows.append([(n.split()[0], f"rk:{k}:{sort}:0") for k, (n, _) in stats.METRICS.items()])
    nav = nav_row(f"rk:{metric}:{sort}", page, pages)
    if nav:
        rows.append(nav)
    rows.append([("⬅️ Ranking", "rk"), MENU_ROW[0]])
    await show(cb, "\n".join(lines), kb(rows))


# ================================================================== COMPUTE
async def render_compute(target: Message | CallbackQuery, force: bool) -> None:
    if not compute.enabled():
        await show(target, compute.setup_text(), kb([[("📚 Other projects", "np:list:0")], MENU_ROW]))
        return
    try:
        text = compute.report_text(await compute.fetch_usage(force=force))
    except compute.ComputeError as exc:
        text = f"💻 <b>Neon usage</b>\n❌ {esc(str(exc))}"
    await show(target, text, kb([[("🔄 Refresh", "cu:r")], [("📚 Other projects", "np:list:0")], MENU_ROW]))


@panel_router.callback_query(F.data == "cu")
async def cb_compute(cb: CallbackQuery) -> None:
    await render_compute(cb, force=False)


@panel_router.callback_query(F.data == "cu:r")
async def cb_compute_refresh(cb: CallbackQuery) -> None:
    await render_compute(cb, force=True)


@panel_router.message(Command("compute"))
async def cmd_compute(message: Message) -> None:
    await render_compute(message, force=True)


# ======================================================= OTHER NEON PROJECTS
class NeonAdd(StatesGroup):
    key = State()
    pick = State()
    manual = State()
    limit = State()


class NeonEdit(StatesGroup):
    limit = State()
    key = State()


NEON_PAGE = 8
NEON_PARALLEL = 5                                   # Neon API requests at the same time
KEY_RE = re.compile(r"[A-Za-z0-9_\-]{20,200}")
PROJECT_RE = re.compile(r"[a-z0-9][a-z0-9\-]{2,63}")
LIMIT_RE = re.compile(r"[0-9]{1,6}")
CANCEL_ROW = [("✖️ Cancel", "np:list:0")]
EXPIRED = "This step has expired - start again."


def _unit() -> str:
    return "compute hours" if get_settings().compute_metric == "compute" else "active hours"


def _usage_icon(percent: float) -> str:
    if percent >= 90:
        return "🚨"
    return "⚠️" if percent >= 50 else "🟢"


def _problem(exc: compute.ComputeError) -> str:
    return f"❌ {esc(str(exc))}"


async def _complain(target: Message | CallbackQuery, text: str) -> None:
    """A popup for button presses, a reply for typed input. `text` is plain text."""
    if isinstance(target, CallbackQuery):
        await target.answer(text[:190], show_alert=True)
    else:
        await target.answer(esc(text), reply_markup=kb([CANCEL_ROW]))


async def _take_secret(message: Message) -> str:
    """Read a message holding an API key and delete it from the chat."""
    value = (message.text or message.caption or "").strip()
    try:
        await message.delete()
    except TelegramAPIError:
        await message.answer("⚠️ I could not delete your message with the key - please delete it yourself.")
    return value


def _parse_limit(text: str | None) -> int | None:
    text = (text or "").strip()
    if not LIMIT_RE.fullmatch(text) or int(text) < 1:
        return None
    return int(text)


# ---------------------------------------------------------------- list / view
async def render_projects(target: Message | CallbackQuery, page: int, force: bool = False) -> None:
    back = [("⬅️ Back", "cu"), MENU_ROW[0]]
    try:
        items = await compute.list_projects()
    except compute.ComputeError as exc:
        await show(target, f"📚 <b>Other Neon projects</b>\n{_problem(exc)}", kb([[("🔄 Retry", "np:list:0")], back]))
        return
    chunk, page, pages = paginate(items, page, NEON_PAGE)
    gate = asyncio.Semaphore(NEON_PARALLEL)

    async def line(item: compute.Project, fresh: bool) -> str:
        name = esc(label(item.name, 40))
        async with gate:
            try:
                u = await compute.fetch_project_usage(item, force=fresh)
            except compute.ComputeError as exc:
                return f"❌ <b>{name}</b>: {esc(str(exc))}"
        return (
            f"{_usage_icon(u.percent)} <b>{name}</b>: {u.percent:.0f}% ({u.used:.1f} / {u.limit:.0f} h), "
            f"resets {u.reset_at:%d %b}"
        )

    if force:  # "Refresh all" also re-reads the pages that are not on screen
        shown = {item.row_id for item in chunk}
        await asyncio.gather(*(line(item, True) for item in items if item.row_id not in shown))
    lines = [f"📚 <b>Other Neon projects</b> ({len(items)})", ""]
    lines += await asyncio.gather(*(line(item, force) for item in chunk))
    if not items:
        lines.append("None added yet. Press ➕ Add project.")
    else:
        lines.append(f"\n<i>{_unit().capitalize()}. Updated {datetime.now(timezone.utc):%H:%M} UTC.</i>")
    buttons = [(label(item.name, 28), f"np:v:{item.row_id}") for item in chunk]
    rows = [buttons[i : i + 2] for i in range(0, len(buttons), 2)]
    nav = nav_row("np:list", page, pages)
    if nav:
        rows.append(nav)
    rows.append([("➕ Add project", "np:add")] + ([("🔄 Refresh all", f"np:ref:{page}")] if items else []))
    rows.append(back)
    await show(target, "\n".join(lines), kb(rows))


async def _find_project(target: Message | CallbackQuery, row_id: int) -> compute.Project | None:
    try:
        item = await compute.get_project(row_id)
    except compute.ComputeError as exc:
        await _complain(target, str(exc))
        return None
    if item is None:
        await _complain(target, "That project is no longer in the list.")
    return item


async def render_project(target: Message | CallbackQuery, row_id: int, force: bool = False) -> None:
    item = await _find_project(target, row_id)
    if item is None:
        return
    try:
        text = compute.report_text(await compute.fetch_project_usage(item, force=force))
    except compute.ComputeError as exc:
        text = f"💻 <b>Neon usage</b> - project <code>{esc(item.name)}</code>\n{_problem(exc)}"
    text += f"\n🔑 API key: ••••{esc(item.api_key[-4:])} • id <code>{esc(item.project_id)}</code>"
    rows = [
        [("🔄 Refresh", f"np:vr:{row_id}"), ("✏️ Change limit", f"np:el:{row_id}")],
        [("🔑 Replace key", f"np:ek:{row_id}"), ("🗑 Remove", f"np:rm:{row_id}")],
        [("⬅️ Back", "np:list:0"), MENU_ROW[0]],
    ]
    await show(target, text, kb(rows))


@panel_router.callback_query(F.data.startswith("np:list:"))
async def cb_projects(cb: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await render_projects(cb, cb_int(cb.data, 2))


@panel_router.callback_query(F.data.startswith("np:ref:"))
async def cb_projects_refresh(cb: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await render_projects(cb, cb_int(cb.data, 2), force=True)


@panel_router.callback_query(F.data.startswith("np:v:"))
async def cb_project(cb: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await render_project(cb, cb_int(cb.data, 2))


@panel_router.callback_query(F.data.startswith("np:vr:"))
async def cb_project_refresh(cb: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await render_project(cb, cb_int(cb.data, 2), force=True)


# ----------------------------------------------------------------------- add
@panel_router.callback_query(F.data == "np:add")
async def cb_neon_add(cb: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await state.set_state(NeonAdd.key)
    await show(
        cb,
        "➕ <b>Step 1/3</b>\nSend the <b>Neon API key</b> of that account.\n"
        "(I delete your message after reading it)\n\n"
        "<i>Neon Console → your avatar → Account settings → API keys.</i>",
        kb([CANCEL_ROW]),
    )


async def _show_picker(target: Message | CallbackQuery, state: FSMContext, page: int) -> None:
    projects = (await state.get_data()).get("np_projects") or []
    try:
        added = {item.project_id for item in await compute.list_projects()}
    except compute.ComputeError as exc:
        await _complain(target, str(exc))
        return
    names = [name for _, name in projects]
    buttons = []
    for index, (project_id, name) in enumerate(projects):
        text = f"{name} ({project_id})" if names.count(name) > 1 else name
        mark = "✔️ " if project_id in added or compute.is_main_project(project_id) else ""
        buttons.append((label(mark + text, 40), f"np:pick:{index}"))
    chunk, page, pages = paginate(buttons, page, NEON_PAGE)
    rows = [chunk[i : i + 2] for i in range(0, len(chunk), 2)]
    nav = nav_row("np:ppg", page, pages)
    if nav:
        rows.append(nav)
    rows.append([("⌨️ Type project ID", "np:manual")])
    rows.append(CANCEL_ROW)
    await show(target, "➕ <b>Step 2/3</b>\nChoose the project:\n<i>✔️ = already tracked</i>", kb(rows))


async def _ask_project_id(target: Message | CallbackQuery, state: FSMContext, reason: str = "") -> None:
    await state.set_state(NeonAdd.manual)
    await show(
        target,
        f"➕ <b>Step 2/3</b>\n{reason}Send the <b>project ID</b> (Neon Console → Project settings → General).",
        kb([CANCEL_ROW]),
    )


@panel_router.message(StateFilter(NeonAdd.key), ~F.text.startswith("/"))
async def on_neon_key(message: Message, state: FSMContext) -> None:
    api_key = await _take_secret(message)
    if not KEY_RE.fullmatch(api_key):
        await _complain(message, "That does not look like a Neon API key. Send it again.")
        return
    await message.answer("⏳ Checking the key…")
    try:
        projects = await compute.discover_projects(api_key)
    except compute.ComputeError as exc:
        await _complain(message, f"{exc}. Send the key again.")
        return
    if await state.get_state() != NeonAdd.key.state:
        return  # cancelled, or another message was handled first
    await state.update_data(np_key=api_key, np_projects=[list(pair) for pair in projects])
    if projects:
        await state.set_state(NeonAdd.pick)
        await _show_picker(message, state, 0)
    else:
        await _ask_project_id(message, state, "This key cannot list projects.\n")


@panel_router.callback_query(F.data.startswith("np:ppg:"))
async def cb_neon_picker_page(cb: CallbackQuery, state: FSMContext) -> None:
    if not (await state.get_data()).get("np_projects"):
        await cb.answer(EXPIRED, show_alert=True)
        return
    await _show_picker(cb, state, cb_int(cb.data, 2))


@panel_router.callback_query(F.data == "np:manual")
async def cb_neon_manual(cb: CallbackQuery, state: FSMContext) -> None:
    if not (await state.get_data()).get("np_key"):
        await cb.answer(EXPIRED, show_alert=True)
        return
    await _ask_project_id(cb, state)


async def _choose_project(target: Message | CallbackQuery, state: FSMContext, project_id: str) -> None:
    api_key = (await state.get_data()).get("np_key")
    if not api_key:
        await _complain(target, EXPIRED)
        return
    if compute.is_main_project(project_id):
        await _complain(target, "That is your main project - it is already shown under Neon usage.")
        return
    try:
        if any(item.project_id == project_id for item in await compute.list_projects()):
            await _complain(target, "Already added. Open it in the list to change its key or limit.")
            return
        usage = await compute.read_project(project_id, api_key)
    except compute.ComputeError as exc:
        await _complain(target, str(exc))
        return
    if await state.get_state() not in (NeonAdd.pick.state, NeonAdd.manual.state):
        return
    await state.update_data(np_pid=project_id, np_name=usage.project_name)
    await state.set_state(NeonAdd.limit)
    await show(
        target,
        f"➕ <b>Step 3/3</b> - <code>{esc(usage.project_name)}</code>\n"
        f"Monthly limit in {_unit()}?\nPress the button or type a number.",
        kb([[(f"{compute.DEFAULT_LIMIT} (Free plan)", "np:deflim")], CANCEL_ROW]),
    )


@panel_router.callback_query(F.data.startswith("np:pick:"))
async def cb_neon_pick(cb: CallbackQuery, state: FSMContext) -> None:
    projects = (await state.get_data()).get("np_projects") or []
    index = cb_int(cb.data, 2, -1)
    if not 0 <= index < len(projects):
        await cb.answer(EXPIRED, show_alert=True)
        return
    await _choose_project(cb, state, projects[index][0])


@panel_router.message(StateFilter(NeonAdd.pick, NeonAdd.manual), ~F.text.startswith("/"))
async def on_neon_project_id(message: Message, state: FSMContext) -> None:
    text = (message.text or "").strip()
    if text.startswith("napi_"):  # a key sent again: do not leave it in the chat
        await _take_secret(message)
    if not PROJECT_RE.fullmatch(text):
        await _complain(message, "That is not a project ID (it looks like odd-union-12345678). Send it again.")
        return
    await _choose_project(message, state, text)


async def _finish_add(target: Message | CallbackQuery, state: FSMContext, limit: int) -> None:
    data = await state.get_data()
    if await state.get_state() != NeonAdd.limit.state or not data.get("np_pid"):
        await _complain(target, EXPIRED)
        return
    try:
        item = await compute.add_project(data["np_pid"], data["np_name"], data["np_key"], limit)
    except compute.ComputeError as exc:
        await _complain(target, str(exc))
        return
    await state.clear()
    try:
        u = await compute.fetch_project_usage(item)
        text = (
            f"✅ Added <b>{esc(item.name)}</b>: {u.percent:.0f}% used ({u.used:.1f} / {u.limit:.0f} h)\n"
            "It is checked every hour."
        )
    except compute.ComputeError as exc:
        text = f"✅ Added <b>{esc(item.name)}</b>.\n{_problem(exc)}"
    await show(
        target, text,
        kb([[("🔎 Open project", f"np:v:{item.row_id}"), ("📚 Other projects", "np:list:0")], MENU_ROW]),
    )


@panel_router.callback_query(F.data == "np:deflim")
async def cb_neon_default_limit(cb: CallbackQuery, state: FSMContext) -> None:
    await _finish_add(cb, state, compute.DEFAULT_LIMIT)


@panel_router.message(StateFilter(NeonAdd.limit), ~F.text.startswith("/"))
async def on_neon_limit(message: Message, state: FSMContext) -> None:
    limit = _parse_limit(message.text)
    if limit is None:
        await _complain(message, "Send a whole number from 1 to 999999.")
        return
    await _finish_add(message, state, limit)


# ------------------------------------------------------------- edit / remove
@panel_router.callback_query(F.data.startswith("np:el:"))
async def cb_neon_edit_limit(cb: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    item = await _find_project(cb, cb_int(cb.data, 2))
    if item is None:
        return
    await state.set_state(NeonEdit.limit)
    await state.update_data(np_row=item.row_id)
    await show(
        cb,
        f"✏️ <b>{esc(item.name)}</b>\nCurrent limit: {item.limit} h. Send the new monthly limit in {_unit()}.",
        kb([[("✖️ Cancel", f"np:v:{item.row_id}")]]),
    )


@panel_router.message(StateFilter(NeonEdit.limit), ~F.text.startswith("/"))
async def on_neon_new_limit(message: Message, state: FSMContext) -> None:
    limit = _parse_limit(message.text)
    if limit is None:
        await _complain(message, "Send a whole number from 1 to 999999.")
        return
    item = await _find_project(message, (await state.get_data()).get("np_row", 0))
    if item is None:
        await state.clear()
        return
    try:
        await compute.set_project_limit(item, limit)
    except compute.ComputeError as exc:
        await _complain(message, str(exc))
        return
    await state.clear()
    await render_project(message, item.row_id)


@panel_router.callback_query(F.data.startswith("np:ek:"))
async def cb_neon_edit_key(cb: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    item = await _find_project(cb, cb_int(cb.data, 2))
    if item is None:
        return
    await state.set_state(NeonEdit.key)
    await state.update_data(np_row=item.row_id)
    await show(
        cb,
        f"🔑 <b>{esc(item.name)}</b>\nSend the new Neon API key.\n(I delete your message after reading it)",
        kb([[("✖️ Cancel", f"np:v:{item.row_id}")]]),
    )


@panel_router.message(StateFilter(NeonEdit.key), ~F.text.startswith("/"))
async def on_neon_new_key(message: Message, state: FSMContext) -> None:
    api_key = await _take_secret(message)
    if not KEY_RE.fullmatch(api_key):
        await _complain(message, "That does not look like a Neon API key. Send it again.")
        return
    item = await _find_project(message, (await state.get_data()).get("np_row", 0))
    if item is None:
        await state.clear()
        return
    try:
        await compute.set_project_key(item, api_key)
    except compute.ComputeError as exc:
        await _complain(message, f"{exc}. The old key is kept - send another key.")
        return
    await state.clear()
    await render_project(message, item.row_id)


@panel_router.callback_query(F.data.startswith("np:rm:"))
async def cb_neon_remove(cb: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    item = await _find_project(cb, cb_int(cb.data, 2))
    if item is None:
        return
    await show(
        cb,
        f"🗑 Stop tracking <b>{esc(item.name)}</b>?\nNothing in Neon is deleted.",
        kb([[("✅ Yes, remove", f"np:rmok:{item.row_id}"), ("✖️ No", f"np:v:{item.row_id}")]]),
    )


@panel_router.callback_query(F.data.startswith("np:rmok:"))
async def cb_neon_remove_ok(cb: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    try:
        await compute.remove_project(cb_int(cb.data, 2))
    except compute.ComputeError as exc:
        await cb.answer(str(exc)[:190], show_alert=True)
        return
    await cb.answer("Removed")
    await render_projects(cb, 0)


# =================================================================== OWNERSHIP
async def render_owners(cb: CallbackQuery, page: int) -> None:
    chats = await db.list_chats()
    if not chats:
        await show(cb, "👑 No monitored chats yet.", kb([MENU_ROW]))
        return
    chunk, page, pages = paginate(chats, page, OWNER_PAGE)
    lines = [f"👑 <b>Ownership</b> ({len(chats)} chats)"]
    for c in chunk:
        lines.append(f"\n{chat_icon(c)} <b>{esc(c['title'])}</b> ({c['kind']})")
        lines.append(owner_line(c))
        lines += age_lines(c)
    lines.append(
        "\n<i>Owner = the chat's creator as reported by Telegram. Telegram hides a chat's creation date "
        "from bots, so age is monitored-since plus the earliest readable post (🕰 Probe).</i>"
    )
    rows = []
    nav = nav_row("ow", page, pages)
    if nav:
        rows.append(nav)
    rows.append([("🔄 Refresh owners", f"ow:r:{page}"), ("🕰 Probe ages", f"ow:p:{page}")])
    rows.append(MENU_ROW)
    await show(cb, "\n".join(lines), kb(rows))


@panel_router.callback_query(F.data.regexp(r"^ow:\d+$"))
async def cb_owners(cb: CallbackQuery) -> None:
    await render_owners(cb, cb_int(cb.data, 1))


@panel_router.callback_query(F.data.startswith("ow:r:"))
async def cb_owners_refresh(cb: CallbackQuery, bot: Bot) -> None:
    page = cb_int(cb.data, 2)
    chats = await db.list_chats()
    await cb.answer("Refreshing…")
    for index, c in enumerate(chats, 1):
        await show(cb, f"🔄 Refreshing owners… {index}/{len(chats)}\n<b>{esc(c['title'])}</b>")
        try:
            await monitor.check_chat(bot, c["chat_id"], immediate=True, force_owner=True)
        except Exception:
            logger.exception("Owner refresh failed for %s", c["chat_id"])
        await asyncio.sleep(monitor.CHECK_PAUSE)
    await render_owners(cb, page)


@panel_router.callback_query(F.data.startswith("ow:p:"))
async def cb_owners_probe(cb: CallbackQuery, bot: Bot) -> None:
    page = cb_int(cb.data, 2)
    now = datetime.now(timezone.utc)
    todo = [
        c for c in await db.list_chats()
        if c["first_post_at"] is None
        and (c["age_checked_at"] is None or now - c["age_checked_at"] > timedelta(days=PROBE_RETRY_DAYS))
    ][:PROBE_BATCH]
    if not todo:
        await cb.answer("Nothing to probe right now.", show_alert=True)
        return
    await cb.answer("Probing…")
    admin_id = get_settings().admin_id
    for index, c in enumerate(todo, 1):
        await show(cb, f"🕰 Probing chat ages… {index}/{len(todo)}\n<b>{esc(c['title'])}</b>")
        found = await ownership.probe_first_post(bot, c["chat_id"], admin_id)
        await db.save_age(c["chat_id"], found)
    await render_owners(cb, page)
