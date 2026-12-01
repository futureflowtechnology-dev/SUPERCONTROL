"""Database layer: pool, schema and all SQL. Tables are prefixed `sw_` (safe to share a Neon DB)."""
from __future__ import annotations

import asyncio
import logging
from typing import Optional

import asyncpg

from config import get_settings

logger = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS sw_chats (
    chat_id BIGINT PRIMARY KEY,
    title TEXT NOT NULL,
    kind TEXT NOT NULL,                       -- 'group' | 'channel'
    username TEXT,                            -- public @username last seen (without @)
    bot_status TEXT NOT NULL DEFAULT '',      -- the bot's own role in the chat
    can_post BOOLEAN,                         -- channels: may the bot post?
    member_count INT,
    health TEXT NOT NULL DEFAULT 'ok',        -- 'ok' | 'problem'
    problem TEXT NOT NULL DEFAULT '',
    fail_count INT NOT NULL DEFAULT 0,        -- consecutive failed checks (unconfirmed)
    muted BOOLEAN NOT NULL DEFAULT FALSE,
    added_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_checked_at TIMESTAMPTZ,
    last_alert_at TIMESTAMPTZ
);
CREATE TABLE IF NOT EXISTS sw_events (
    id BIGSERIAL PRIMARY KEY,
    chat_id BIGINT NOT NULL,
    title TEXT NOT NULL,
    kind TEXT NOT NULL,                       -- problem | recovered | change | migrated | added | removed
    detail TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_sw_events_time ON sw_events (created_at DESC);
CREATE TABLE IF NOT EXISTS sw_daily (
    chat_id BIGINT NOT NULL,
    day DATE NOT NULL,                        -- UTC day
    joins INT NOT NULL DEFAULT 0,
    leaves INT NOT NULL DEFAULT 0,
    posts INT NOT NULL DEFAULT 0,
    PRIMARY KEY (chat_id, day)
);
CREATE TABLE IF NOT EXISTS sw_kv (key TEXT PRIMARY KEY, value TEXT NOT NULL);
ALTER TABLE sw_chats ADD COLUMN IF NOT EXISTS owner_id BIGINT;
ALTER TABLE sw_chats ADD COLUMN IF NOT EXISTS owner_name TEXT;
ALTER TABLE sw_chats ADD COLUMN IF NOT EXISTS owner_username TEXT;
ALTER TABLE sw_chats ADD COLUMN IF NOT EXISTS owner_anonymous BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE sw_chats ADD COLUMN IF NOT EXISTS owner_checked_at TIMESTAMPTZ;
ALTER TABLE sw_chats ADD COLUMN IF NOT EXISTS first_post_at TIMESTAMPTZ;
ALTER TABLE sw_chats ADD COLUMN IF NOT EXISTS age_checked_at TIMESTAMPTZ;
CREATE TABLE IF NOT EXISTS sw_neon_projects (
    id BIGSERIAL PRIMARY KEY,
    project_id TEXT NOT NULL UNIQUE,          -- Neon project id
    name TEXT NOT NULL,
    api_key TEXT NOT NULL,                    -- stored as plain text: protect this database
    limit_hours INT NOT NULL DEFAULT 100,
    alert_state TEXT NOT NULL DEFAULT '{}',   -- JSON: which alerts were already sent
    added_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""

_pool: Optional[asyncpg.Pool] = None
_pool_lock = asyncio.Lock()


async def get_pool() -> asyncpg.Pool:
    global _pool
    if _pool is not None:
        return _pool
    async with _pool_lock:
        if _pool is None:
            _pool = await asyncpg.create_pool(
                dsn=get_settings().database_url,
                min_size=1,
                max_size=5,
                ssl="require",
                statement_cache_size=0,  # required for Neon pooled (pgbouncer) endpoint
                max_inactive_connection_lifetime=240,
                command_timeout=30,
            )
            logger.info("Database pool created")
    return _pool


async def close_pool() -> None:
    global _pool
    if _pool is not None:
        await _pool.close()
        _pool = None


async def init_db() -> None:
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(SCHEMA)  # idempotent
    logger.info("Schema ready")


async def _fetch(query: str, *args) -> list[asyncpg.Record]:
    return await (await get_pool()).fetch(query, *args)


async def _fetchrow(query: str, *args) -> Optional[asyncpg.Record]:
    return await (await get_pool()).fetchrow(query, *args)


async def _fetchval(query: str, *args):
    return await (await get_pool()).fetchval(query, *args)


async def _execute(query: str, *args) -> str:
    return await (await get_pool()).execute(query, *args)


# ------------------------------------------------------------------- chats
async def upsert_chat(chat_id: int, title: str, kind: str, username: Optional[str]) -> bool:
    """Register a chat. Returns True when it is new. The stored username is kept on conflict."""
    row = await _fetchrow(
        "INSERT INTO sw_chats (chat_id, title, kind, username) VALUES ($1, $2, $3, $4) "
        "ON CONFLICT (chat_id) DO UPDATE SET kind = EXCLUDED.kind RETURNING (xmax = 0) AS inserted",
        chat_id, title, kind, username,
    )
    return bool(row and row["inserted"])


async def list_chats() -> list[asyncpg.Record]:
    return await _fetch("SELECT * FROM sw_chats ORDER BY (health = 'problem') DESC, lower(title), chat_id")


async def get_chat_row(chat_id: int) -> Optional[asyncpg.Record]:
    return await _fetchrow("SELECT * FROM sw_chats WHERE chat_id = $1", chat_id)


async def remove_chat(chat_id: int) -> None:
    await _execute("DELETE FROM sw_daily WHERE chat_id = $1", chat_id)
    await _execute("DELETE FROM sw_chats WHERE chat_id = $1", chat_id)


async def tracked_ids() -> list[int]:
    return [r["chat_id"] for r in await _fetch("SELECT chat_id FROM sw_chats")]


async def toggle_muted(chat_id: int) -> Optional[bool]:
    return await _fetchval("UPDATE sw_chats SET muted = NOT muted WHERE chat_id = $1 RETURNING muted", chat_id)


async def save_snapshot(
    chat_id: int, title: str, username: Optional[str], bot_status: str,
    can_post: Optional[bool], member_count: Optional[int],
) -> None:
    await _execute(
        "UPDATE sw_chats SET title = $2, username = $3, bot_status = $4, can_post = $5, "
        "member_count = $6, last_checked_at = now() WHERE chat_id = $1",
        chat_id, title, username, bot_status, can_post, member_count,
    )


async def set_health(chat_id: int, health: str, problem: str, fail_count: int, alerted: bool) -> None:
    await _execute(
        "UPDATE sw_chats SET health = $2, problem = $3, fail_count = $4, last_checked_at = now(), "
        "last_alert_at = CASE WHEN $5::boolean THEN now() ELSE last_alert_at END WHERE chat_id = $1",
        chat_id, health, problem, fail_count, alerted,
    )


async def set_fail_count(chat_id: int, fail_count: int) -> None:
    await _execute(
        "UPDATE sw_chats SET fail_count = $2, last_checked_at = now() WHERE chat_id = $1", chat_id, fail_count
    )


async def migrate_chat(old_id: int, new_id: int) -> None:
    """A group was upgraded to a supergroup and got a new chat id."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            exists = await conn.fetchval("SELECT 1 FROM sw_chats WHERE chat_id = $1", new_id)
            if exists:
                await conn.execute("DELETE FROM sw_chats WHERE chat_id = $1", old_id)
            else:
                await conn.execute(
                    "UPDATE sw_chats SET chat_id = $2, kind = 'group', fail_count = 0 WHERE chat_id = $1",
                    old_id, new_id,
                )
            await conn.execute("UPDATE sw_events SET chat_id = $2 WHERE chat_id = $1", old_id, new_id)
            await conn.execute(
                "INSERT INTO sw_daily (chat_id, day, joins, leaves, posts) "
                "SELECT $2::bigint, day, joins, leaves, posts FROM sw_daily WHERE chat_id = $1 "
                "ON CONFLICT (chat_id, day) DO UPDATE SET joins = sw_daily.joins + EXCLUDED.joins, "
                "leaves = sw_daily.leaves + EXCLUDED.leaves, posts = sw_daily.posts + EXCLUDED.posts",
                old_id, new_id,
            )
            await conn.execute("DELETE FROM sw_daily WHERE chat_id = $1", old_id)


async def save_owner(chat_id: int, owner: Optional[tuple]) -> None:
    """owner = (user_id, full_name, username, anonymous) or None (keeps the previous owner)."""
    if owner is None:
        await _execute("UPDATE sw_chats SET owner_checked_at = now() WHERE chat_id = $1", chat_id)
        return
    await _execute(
        "UPDATE sw_chats SET owner_id = $2, owner_name = $3, owner_username = $4, owner_anonymous = $5, "
        "owner_checked_at = now() WHERE chat_id = $1",
        chat_id, owner[0], owner[1], owner[2], owner[3],
    )


async def save_age(chat_id: int, first_post_at) -> None:
    await _execute(
        "UPDATE sw_chats SET first_post_at = COALESCE($2, first_post_at), age_checked_at = now() "
        "WHERE chat_id = $1",
        chat_id, first_post_at,
    )


# ------------------------------------------------------------------- stats
async def add_daily(rows: list[tuple]) -> None:
    """rows: (chat_id, day, joins, leaves, posts) - added to the existing day totals."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.executemany(
                "INSERT INTO sw_daily (chat_id, day, joins, leaves, posts) VALUES ($1, $2, $3, $4, $5) "
                "ON CONFLICT (chat_id, day) DO UPDATE SET joins = sw_daily.joins + EXCLUDED.joins, "
                "leaves = sw_daily.leaves + EXCLUDED.leaves, posts = sw_daily.posts + EXCLUDED.posts",
                rows,
            )


async def daily_totals(today) -> list[asyncpg.Record]:
    return await _fetch(
        "SELECT c.chat_id, c.title, c.kind, c.member_count, c.added_at, "
        "COALESCE(SUM(d.joins) FILTER (WHERE d.day = $1), 0)::int AS joins_today, "
        "COALESCE(SUM(d.joins), 0)::int AS joins_total, "
        "COALESCE(SUM(d.leaves) FILTER (WHERE d.day = $1), 0)::int AS leaves_today, "
        "COALESCE(SUM(d.leaves), 0)::int AS leaves_total, "
        "COALESCE(SUM(d.posts) FILTER (WHERE d.day = $1), 0)::int AS posts_today, "
        "COALESCE(SUM(d.posts), 0)::int AS posts_total "
        "FROM sw_chats c LEFT JOIN sw_daily d ON d.chat_id = c.chat_id GROUP BY c.chat_id",
        today,
    )


# ---------------------------------------------------------------- key-value
async def kv_get(key: str) -> Optional[str]:
    return await _fetchval("SELECT value FROM sw_kv WHERE key = $1", key)


async def kv_set(key: str, value: str) -> None:
    await _execute(
        "INSERT INTO sw_kv (key, value) VALUES ($1, $2) ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
        key, value,
    )


# ----------------------------------------------------- other Neon projects
async def list_neon_projects() -> list[asyncpg.Record]:
    return await _fetch("SELECT * FROM sw_neon_projects ORDER BY lower(name), id")


async def add_neon_project(project_id: str, name: str, api_key: str, limit_hours: int) -> asyncpg.Record:
    """Insert a project, or update it (and restart its alerts) when it is already stored."""
    return await _fetchrow(
        "INSERT INTO sw_neon_projects (project_id, name, api_key, limit_hours) VALUES ($1, $2, $3, $4) "
        "ON CONFLICT (project_id) DO UPDATE SET name = EXCLUDED.name, api_key = EXCLUDED.api_key, "
        "limit_hours = EXCLUDED.limit_hours, alert_state = '{}' RETURNING *",
        project_id, name, api_key, limit_hours,
    )


async def set_neon_limit(row_id: int, limit_hours: int) -> None:
    """A new limit restarts the usage alerts for that project."""
    await _execute(
        "UPDATE sw_neon_projects SET limit_hours = $2, alert_state = '{}' WHERE id = $1", row_id, limit_hours
    )


async def set_neon_key(row_id: int, api_key: str) -> None:
    await _execute("UPDATE sw_neon_projects SET api_key = $2 WHERE id = $1", row_id, api_key)


async def set_neon_alert_state(row_id: int, alert_state: str) -> None:
    await _execute("UPDATE sw_neon_projects SET alert_state = $2 WHERE id = $1", row_id, alert_state)


async def delete_neon_project(row_id: int) -> None:
    await _execute("DELETE FROM sw_neon_projects WHERE id = $1", row_id)


# ------------------------------------------------------------------ events
async def add_event(chat_id: int, title: str, kind: str, detail: str) -> None:
    await _execute(
        "INSERT INTO sw_events (chat_id, title, kind, detail) VALUES ($1, $2, $3, $4)",
        chat_id, title, kind, detail[:500],
    )


async def recent_events(limit: int) -> list[asyncpg.Record]:
    return await _fetch(
        "SELECT chat_id, title, kind, detail, created_at FROM sw_events ORDER BY id DESC LIMIT $1", limit
    )


async def cleanup_events(days: int) -> int:
    value = await _fetchval(
        "WITH d AS (DELETE FROM sw_events WHERE created_at < now() - make_interval(days => $1::int) "
        "RETURNING 1) SELECT count(*) FROM d",
        days,
    )
    return int(value)
