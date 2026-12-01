"""Neon compute-hours tracking: reads the project's usage from the Neon API and warns early.

Uses GET /projects/{id} (current billing period: compute_time_seconds, active_time_seconds,
consumption_period_start, quota_reset_at). The call does not wake the database. Neon states that these
numbers are indicative, so treat the Neon console as the source of truth for billing.

The main project comes from the NEON_* variables. Other projects (each with its own API key) are added
from the admin panel, stored in sw_neon_projects and kept in memory, so the hourly checks read nothing
from the database and write to it only when an alert state changes.
"""
from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from typing import Any, Optional
from urllib.parse import quote

import aiohttp
from aiogram import Bot

import db
import monitor
from config import get_settings
from ui import esc

logger = logging.getLogger(__name__)

API_BASE = "https://console.neon.tech/api/v2"
FIRST_DELAY = 60          # seconds after startup before the first check
CHECK_EVERY = 3600        # seconds between automatic checks (the API call does not wake the DB)
THRESHOLDS = (50, 80, 90, 100)
MIN_FORECAST_HOURS = 6    # no pace forecast before this much of the period has elapsed
CACHE_SECONDS = 120       # button presses within this window reuse the last reading
KV_KEY = "compute_alert"
BAR_WIDTH = 12
DEFAULT_LIMIT = 100       # monthly compute hours of the Neon Free plan
ERROR_ALERT_AFTER = 3     # temporary errors in a row before the "cannot read" alert


class ComputeError(Exception):
    """Readable problem while talking to the Neon API."""

    def __init__(self, message: str, status: Optional[int] = None) -> None:
        super().__init__(message)
        self.status = status  # HTTP status, None when there was no reply


@dataclass
class Usage:
    project_name: str
    compute_hours: float      # CU-hours: 1 h awake at 0.25 vCPU = 0.25 compute hours
    active_hours: float       # hours the database was awake
    period_start: datetime
    reset_at: datetime
    fetched_at: datetime
    limit_override: Optional[float] = None  # set for projects added from the admin panel

    @property
    def used(self) -> float:
        return self.compute_hours if get_settings().compute_metric == "compute" else self.active_hours

    @property
    def limit(self) -> float:
        if self.limit_override is not None:
            return float(self.limit_override)
        return float(get_settings().compute_limit_hours)

    @property
    def percent(self) -> float:
        return self.used / self.limit * 100

    def projected(self) -> Optional[float]:
        """Usage expected at the reset date if the pace so far continues."""
        elapsed = (self.fetched_at - self.period_start).total_seconds() / 3600
        total = (self.reset_at - self.period_start).total_seconds() / 3600
        if elapsed < MIN_FORECAST_HOURS or total <= 0:
            return None
        return self.used / elapsed * total


_project_id = ""
_last: Optional[Usage] = None
_state: dict[str, Any] = {}
_task: Optional["asyncio.Task[None]"] = None


def enabled() -> bool:
    return bool(get_settings().neon_api_key)


# --------------------------------------------------------------------- API
async def _get(path: str, api_key: Optional[str] = None) -> dict[str, Any]:
    """GET from the Neon API. Without api_key the main project's NEON_API_KEY is used."""
    main = api_key is None
    key = get_settings().neon_api_key if main else api_key
    headers = {"Authorization": f"Bearer {key}", "Accept": "application/json"}
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as session:
            async with session.get(API_BASE + path, headers=headers) as resp:
                if resp.status in (401, 403):
                    hint = " - check NEON_API_KEY" if main else ""
                    raise ComputeError(f"Neon rejected the API key{hint}", resp.status)
                if resp.status == 404:
                    hint = " - check NEON_PROJECT_ID" if main else " for this key"
                    raise ComputeError(f"Neon project not found{hint}", 404)
                if resp.status == 429:
                    raise ComputeError("Neon API rate limit - try again in a minute", 429)
                if resp.status >= 400:
                    raise ComputeError(f"Neon API error {resp.status}", resp.status)
                return await resp.json()
    except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
        raise ComputeError("Could not reach the Neon API") from exc


def _parse_dt(value: Any) -> Optional[datetime]:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed if parsed.year >= 2000 else None


async def _resolve_project_id() -> str:
    global _project_id
    configured = get_settings().neon_project_id
    if configured:
        return configured
    if _project_id:
        return _project_id
    projects = (await _get("/projects?limit=20")).get("projects") or []
    if not projects:
        raise ComputeError("No Neon projects found for this API key")
    if len(projects) > 1:
        names = ", ".join(f"{p.get('name')} ({p.get('id')})" for p in projects[:5])
        raise ComputeError(f"Several Neon projects found - set NEON_PROJECT_ID. Found: {names}")
    _project_id = str(projects[0]["id"])
    return _project_id


async def fetch_usage(force: bool = False) -> Usage:
    global _last
    now = datetime.now(timezone.utc)
    if not force and _last is not None and (now - _last.fetched_at).total_seconds() < CACHE_SECONDS:
        return _last
    project_id = await _resolve_project_id()
    project = (await _get(f"/projects/{project_id}")).get("project") or {}
    _last = _build_usage(project, project_id, now)
    return _last


def _build_usage(
    project: dict[str, Any], project_id: str, now: datetime, limit: Optional[float] = None
) -> Usage:
    compute_seconds = project.get("compute_time_seconds") or project.get("cpu_used_sec") or 0
    active_seconds = project.get("active_time_seconds") or 0
    start = _parse_dt(project.get("consumption_period_start"))
    reset = _parse_dt(project.get("quota_reset_at")) or _parse_dt(project.get("consumption_period_end"))
    if start is None or reset is None or reset <= now:  # fall back to the calendar month
        start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        reset = (start + timedelta(days=32)).replace(day=1)
    return Usage(
        project_name=str(project.get("name") or project_id),
        compute_hours=compute_seconds / 3600,
        active_hours=active_seconds / 3600,
        period_start=start,
        reset_at=reset,
        fetched_at=now,
        limit_override=limit,
    )


# ----------------------------------------------------------------- display
def _bar(percent: float) -> str:
    filled = round(min(max(percent, 0), 100) / 100 * BAR_WIDTH)
    return "█" * filled + "░" * (BAR_WIDTH - filled)


def _left(until: datetime) -> str:
    delta = until - datetime.now(timezone.utc)
    return f"{max(delta.days, 0)}d {max(delta.seconds // 3600, 0)}h"


def report_text(u: Usage) -> str:
    metric = "compute hours" if get_settings().compute_metric == "compute" else "active hours"
    remaining = max(u.limit - u.used, 0)
    lines = [
        f"💻 <b>Neon usage</b> - project <code>{esc(u.project_name)}</code>",
        f"{_bar(u.percent)} <b>{u.percent:.0f}%</b>",
        f"Used <b>{u.used:.1f} h</b> of {u.limit:.0f} h ({metric}) • remaining <b>{remaining:.1f} h</b>",
        f"⚙️ Compute hours: {u.compute_hours:.1f} h • 🕒 Active hours: {u.active_hours:.1f} h "
        "(time the database was awake)",
        f"📅 Period: {u.period_start:%d %b} → {u.reset_at:%d %b} (resets in {_left(u.reset_at)})",
    ]
    projected = u.projected()
    if projected is None:
        lines.append("📈 Pace: too early in the period to forecast")
    elif projected > u.limit:
        lines.append(f"📈 Pace: ≈ {projected:.0f} h by the reset - ⚠️ <b>above your {u.limit:.0f} h limit</b>")
    else:
        lines.append(f"📈 Pace: ≈ {projected:.0f} h by the reset - within your limit")
    lines.append(
        f"\n<i>Covers the whole Neon project (every bot sharing this database). Neon calls these figures "
        f"indicative - the Neon console is the source of truth. Updated {u.fetched_at:%H:%M} UTC.</i>"
    )
    return "\n".join(lines)


def setup_text() -> str:
    return (
        "💻 <b>Neon usage</b> is not set up yet.\n\n"
        "1. Neon Console → your avatar → <b>Account settings → API keys</b> → create a key.\n"
        "2. Add it as <code>NEON_API_KEY</code> in your Railway variables (or .env).\n"
        "3. Only if you have several Neon projects, also set <code>NEON_PROJECT_ID</code> "
        "(Project settings → General).\n"
        "4. Optional: <code>COMPUTE_LIMIT_HOURS</code> (default 100).\n\nThen restart the bot."
    )


def summary_line() -> str:
    if _last is None:
        return ""
    return f"\n💻 Neon: {_last.percent:.0f}% used ({_last.used:.1f}/{_last.limit:.0f} h)"


# ------------------------------------------------------------------ alerts
async def _save_state() -> None:
    try:
        await db.kv_set(KV_KEY, json.dumps(_state))
    except Exception:
        logger.warning("Could not persist the compute alert state", exc_info=True)


async def check_and_alert(bot: Bot) -> None:
    """Alert once per threshold (50/80/90/100 %) and once when the pace will exceed the limit."""
    global _state
    usage = await fetch_usage(force=True)
    period = usage.reset_at.date().isoformat()
    state = _state if _state.get("period") == period else {"period": period, "level": 0, "pace": False}
    state = dict(state)
    percent = usage.percent
    level = max((t for t in THRESHOLDS if percent >= t), default=0)
    messages: list[str] = []
    if level > state["level"]:
        state["level"] = level
        if level >= 100:
            messages.append(
                f"🛑 <b>Neon quota reached</b> ({usage.used:.1f}/{usage.limit:.0f} h). Neon will suspend the "
                f"database until the reset on {usage.reset_at:%d %b} - the bot cannot work until then."
            )
        else:
            icon = "🚨" if level >= 90 else "⚠️"
            messages.append(
                f"{icon} <b>Neon compute at {percent:.0f}%</b> - {usage.used:.1f} of {usage.limit:.0f} h used, "
                f"{max(usage.limit - usage.used, 0):.1f} h left until {usage.reset_at:%d %b}."
            )
    projected = usage.projected()
    if projected is not None and projected > usage.limit and not state["pace"] and level < 100:
        state["pace"] = True
        messages.append(
            f"📈 <b>Pace warning</b>: at the current rate you will use ≈ {projected:.0f} h by "
            f"{usage.reset_at:%d %b}, above your {usage.limit:.0f} h limit. Raising CHECK_INTERVAL "
            "(for example 1800) lets the database sleep more."
        )
    if messages:
        if not await monitor.notify_admin(bot, "\n\n".join(messages)):
            return  # not delivered: keep the old state so the alert is retried next hour
    if state != _state:
        _state = state
        await _save_state()


# ---------------------------------------------------------- other projects
@dataclass
class Project:
    """A project added from the admin panel."""

    row_id: int
    project_id: str
    name: str
    api_key: str = field(repr=False)  # never printed in logs
    limit: int = DEFAULT_LIMIT
    state: dict[str, Any] = field(default_factory=dict)
    usage: Optional[Usage] = None
    fails: int = 0


_projects: dict[int, Project] = {}
_loaded = False
_load_lock = asyncio.Lock()


def _from_row(row: Any) -> Project:
    try:
        state = json.loads(row["alert_state"] or "{}")
    except ValueError:
        state = {}
    return Project(
        row_id=row["id"], project_id=row["project_id"], name=row["name"], api_key=row["api_key"],
        limit=row["limit_hours"], state=state,
    )


async def _ensure_loaded() -> None:
    global _loaded
    if _loaded:
        return
    async with _load_lock:
        if _loaded:
            return
        try:
            rows = await db.list_neon_projects()
        except Exception as exc:
            logger.warning("Could not load the added Neon projects", exc_info=True)
            raise ComputeError("Could not read the project list from the database") from exc
        _projects.clear()
        _projects.update({row["id"]: _from_row(row) for row in rows})
        _loaded = True


async def list_projects() -> list[Project]:
    await _ensure_loaded()
    return sorted(_projects.values(), key=lambda p: (p.name.lower(), p.row_id))


async def get_project(row_id: int) -> Optional[Project]:
    await _ensure_loaded()
    return _projects.get(row_id)


def is_main_project(project_id: str) -> bool:
    main_id = get_settings().neon_project_id or _project_id
    return enabled() and bool(main_id) and project_id == main_id


async def discover_projects(api_key: str) -> list[tuple[str, str]]:
    """(project_id, name) pairs this key can list. Empty when the key cannot list projects.

    Raises ComputeError for a rejected key or when Neon cannot be reached.
    """
    found: dict[str, str] = {}
    temporary: Optional[ComputeError] = None

    async def collect(path: str) -> None:
        nonlocal temporary
        try:
            data = await _get(path, api_key)
        except ComputeError as exc:
            if exc.status == 401:
                raise
            if exc.status is None or exc.status == 429 or exc.status >= 500:
                temporary = exc
            return
        for item in data.get("projects") or []:
            found[str(item["id"])] = str(item.get("name") or item["id"])

    await collect("/projects?limit=100")  # enough for organisation keys
    try:  # personal keys list projects per organisation
        orgs = (await _get("/users/me/organizations", api_key)).get("organizations") or []
    except ComputeError as exc:
        if exc.status is None or exc.status == 429 or exc.status >= 500:
            temporary = exc
        orgs = []
    for org in orgs:
        await collect(f"/projects?limit=100&org_id={quote(str(org['id']), safe='')}")
    if not found and temporary is not None:
        raise temporary
    return sorted(found.items(), key=lambda item: item[1].lower())


async def read_project(project_id: str, api_key: str, limit: float = DEFAULT_LIMIT) -> Usage:
    """One fresh reading of any project (also used to test a key before saving it)."""
    project = (await _get(f"/projects/{quote(project_id, safe='')}", api_key)).get("project") or {}
    if not project:
        raise ComputeError("Neon sent an empty reply for this project")
    return _build_usage(project, project_id, datetime.now(timezone.utc), limit)


async def fetch_project_usage(item: Project, force: bool = False) -> Usage:
    now = datetime.now(timezone.utc)
    if not force and item.usage is not None and (now - item.usage.fetched_at).total_seconds() < CACHE_SECONDS:
        return item.usage
    key = item.api_key
    try:
        usage = await read_project(item.project_id, key, item.limit)
    except ComputeError:
        if key == item.api_key:
            item.usage = None  # do not show an old reading next to a failing project
        raise
    # the limit may have been changed while we were waiting for Neon
    item.usage = replace(usage, limit_override=item.limit)
    return item.usage


async def add_project(project_id: str, name: str, api_key: str, limit: int) -> Project:
    await _ensure_loaded()
    try:
        row = await db.add_neon_project(project_id, name, api_key, limit)
    except Exception as exc:
        logger.warning("Could not save a Neon project", exc_info=True)
        raise ComputeError("Could not save to the database - try again") from exc
    item = _from_row(row)
    _projects[item.row_id] = item
    return item


async def set_project_limit(item: Project, limit: int) -> None:
    try:
        await db.set_neon_limit(item.row_id, limit)
    except Exception as exc:
        logger.warning("Could not save a Neon project limit", exc_info=True)
        raise ComputeError("Could not save to the database - try again") from exc
    item.limit = limit
    item.state = {}
    if item.usage is not None:
        item.usage = replace(item.usage, limit_override=limit)


async def set_project_key(item: Project, api_key: str) -> None:
    """Test the new key on this project first, save it only when it works."""
    usage = await read_project(item.project_id, api_key, item.limit)
    try:
        await db.set_neon_key(item.row_id, api_key)
    except Exception as exc:
        logger.warning("Could not save a Neon API key", exc_info=True)
        raise ComputeError("Could not save to the database - try again") from exc
    item.api_key = api_key
    item.usage = usage
    item.fails = 0


async def remove_project(row_id: int) -> None:
    try:
        await db.delete_neon_project(row_id)
    except Exception as exc:
        logger.warning("Could not remove a Neon project", exc_info=True)
        raise ComputeError("Could not save to the database - try again") from exc
    _projects.pop(row_id, None)


async def _store_project_state(item: Project, state: dict[str, Any]) -> None:
    item.state = state
    try:
        await db.set_neon_alert_state(item.row_id, json.dumps(state))
    except Exception:
        logger.warning("Could not persist the alert state of a Neon project", exc_info=True)


def _usage_messages(item: Project, usage: Usage, state: dict[str, Any]) -> list[str]:
    """New alerts for one added project; marks them as sent in `state`."""
    name = esc(item.name)
    percent = usage.percent
    level = max((t for t in THRESHOLDS if percent >= t), default=0)
    messages: list[str] = []
    if level > state["level"]:
        state["level"] = level
        if level >= 100:
            messages.append(
                f"🛑 <b>Neon limit reached</b> - <code>{name}</code>\n{usage.used:.1f} of {usage.limit:.0f} h used. "
                f"If this is the project's Neon quota, its database is suspended until the reset on "
                f"{usage.reset_at:%d %b}."
            )
        else:
            icon = "🚨" if level >= 90 else "⚠️"
            messages.append(
                f"{icon} <b>Neon compute at {percent:.0f}%</b> - <code>{name}</code>\n"
                f"{usage.used:.1f} of {usage.limit:.0f} h used, "
                f"{max(usage.limit - usage.used, 0):.1f} h left until {usage.reset_at:%d %b}."
            )
    projected = usage.projected()
    if projected is not None and projected > usage.limit and not state["pace"] and level < 100:
        state["pace"] = True
        messages.append(
            f"📈 <b>Pace warning</b> - <code>{name}</code>\nAbout {projected:.0f} h expected by "
            f"{usage.reset_at:%d %b}, limit {usage.limit:.0f} h."
        )
    return messages


async def _check_project(bot: Bot, item: Project) -> None:
    key, limit = item.api_key, item.limit

    def outdated() -> bool:  # removed or edited by the admin while we were waiting
        return _projects.get(item.row_id) is not item or (item.api_key, item.limit) != (key, limit)

    try:
        usage = await fetch_project_usage(item, force=True)
    except ComputeError as exc:
        if outdated():
            return
        item.fails += 1
        lasting = exc.status in (401, 403, 404)
        if item.state.get("error") or not (lasting or item.fails >= ERROR_ALERT_AFTER):
            return
        text = f"❌ <b>Cannot read {esc(item.name)}</b>\n{esc(str(exc))}."
        if await monitor.notify_admin(bot, text) and not outdated():
            await _store_project_state(item, {**item.state, "error": True})
        return
    if outdated():
        return
    item.fails = 0
    period = usage.reset_at.date().isoformat()
    if item.state.get("period") == period:
        state = dict(item.state)
    else:
        state = {"period": period, "level": 0, "pace": False}
    state.pop("error", None)  # readable again: a later failure is reported again
    messages = _usage_messages(item, usage, state)
    if messages and not await monitor.notify_admin(bot, "\n\n".join(messages)):
        return  # not delivered: retried next hour
    if not outdated() and state != item.state:
        await _store_project_state(item, state)


async def check_projects(bot: Bot) -> None:
    """Hourly check of every added project; one failing project never blocks the others."""
    for item in await list_projects():
        try:
            await _check_project(bot, item)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Compute check crashed for project %s", item.project_id)


async def _loop(bot: Bot) -> None:
    await asyncio.sleep(FIRST_DELAY)
    while True:
        if enabled():
            try:
                await check_and_alert(bot)
            except asyncio.CancelledError:
                raise
            except ComputeError as exc:
                logger.warning("Compute check failed: %s", exc)
            except Exception:
                logger.exception("Compute check crashed")
        try:
            await check_projects(bot)
        except asyncio.CancelledError:
            raise
        except ComputeError as exc:
            logger.warning("Compute check of added projects failed: %s", exc)
        except Exception:
            logger.exception("Compute check of added projects crashed")
        await asyncio.sleep(CHECK_EVERY)


async def start(bot: Bot) -> None:
    global _state, _task
    if not enabled():
        logger.info("NEON_API_KEY not set - tracking of the main project is off")
    else:
        try:
            _state = json.loads(await db.kv_get(KV_KEY) or "{}")
        except Exception:
            logger.warning("Could not load the compute alert state", exc_info=True)
            _state = {}
    try:
        await _ensure_loaded()
    except ComputeError:
        pass  # already logged; loaded again on the next check or button press
    _task = asyncio.create_task(_loop(bot), name="compute-watch")


async def stop() -> None:
    if _task is not None and not _task.done():
        _task.cancel()
        await asyncio.gather(_task, return_exceptions=True)
