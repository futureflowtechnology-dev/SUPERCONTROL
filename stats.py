"""Join / leave / post statistics: counted in memory, flushed to the DB in batches."""
from __future__ import annotations

import asyncio
import logging
import time
from collections import defaultdict
from datetime import date, datetime, timezone
from typing import Any, Optional

import db
from config import get_settings

logger = logging.getLogger(__name__)

DEDUP_SECONDS = 20       # the same join/leave seen twice (update + service message) counts once
FIELDS = ("joins", "leaves", "posts")
METRICS = {
    "j": ("👥 Joins", "joins"),
    "l": ("🚪 Left", "leaves"),
    "p": ("💬 Posts", "posts"),
    "n": ("📈 Net growth", "net"),
}

_buf: dict[tuple[int, date], list[int]] = defaultdict(lambda: [0, 0, 0])
_tracked: set[int] = set()
_recent: dict[tuple[int, int, str], float] = {}
_task: Optional["asyncio.Task[None]"] = None


def today_utc() -> date:
    return datetime.now(timezone.utc).date()


async def refresh_tracked() -> None:
    global _tracked
    _tracked = set(await db.tracked_ids())


def record(chat_id: int, field: str, amount: int = 1) -> None:
    """Count something for a monitored chat (ignored for chats we do not track)."""
    if chat_id in _tracked and amount > 0:
        _buf[(chat_id, today_utc())][FIELDS.index(field)] += amount


def record_member_change(chat_id: int, user_id: int, field: str) -> None:
    """Join/leave with de-duplication (a chat_member update and a service message can both arrive)."""
    now = time.monotonic()
    if len(_recent) > 5000:
        for key in [k for k, t in _recent.items() if now - t > DEDUP_SECONDS]:
            del _recent[key]
    key = (chat_id, user_id, field)
    last = _recent.get(key)
    if last is not None and now - last < DEDUP_SECONDS:
        return
    _recent[key] = now
    record(chat_id, field)


async def flush() -> None:
    global _buf
    if not _buf:
        return
    pending, _buf = _buf, defaultdict(lambda: [0, 0, 0])
    rows = [(cid, day, j, l, p) for (cid, day), (j, l, p) in pending.items()]
    try:
        await db.add_daily(rows)
    except Exception:
        logger.exception("Stats flush failed - keeping the counts for the next try")
        for cid, day, j, l, p in rows:
            slot = _buf[(cid, day)]
            slot[0] += j
            slot[1] += l
            slot[2] += p


async def _flush_loop() -> None:
    while True:
        await asyncio.sleep(get_settings().stats_flush_interval)  # fewer DB writes = Neon sleeps more
        try:
            await flush()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Stats loop error")


def start() -> None:
    global _task
    _task = asyncio.create_task(_flush_loop(), name="stats-flush")


async def stop() -> None:
    if _task is not None and not _task.done():
        _task.cancel()
        await asyncio.gather(_task, return_exceptions=True)
    await flush()


async def ranking(metric: str, sort: str) -> list[dict[str, Any]]:
    """All chats ranked by one metric. sort: 'd' = today, 't' = total."""
    today = today_utc()
    out: list[dict[str, Any]] = []
    for r in await db.daily_totals(today):
        if metric == "n":
            day_value = r["joins_today"] - r["leaves_today"]
            total = r["joins_total"] - r["leaves_total"]
        else:
            key = METRICS[metric][1]
            day_value, total = r[f"{key}_today"], r[f"{key}_total"]
        days = max(1, (today - r["added_at"].date()).days + 1)
        out.append({
            "chat_id": r["chat_id"], "title": r["title"], "kind": r["kind"],
            "members": r["member_count"], "today": day_value, "total": total, "per_day": total / days,
        })
    first, second = ("today", "total") if sort == "d" else ("total", "today")
    out.sort(key=lambda x: (x[first], x[second]), reverse=True)
    return out
