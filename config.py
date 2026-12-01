"""Environment configuration. Read once at startup, cached afterwards."""
from __future__ import annotations

import logging
import os
import sys
from dataclasses import dataclass
from functools import lru_cache
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from dotenv import load_dotenv

logger = logging.getLogger(__name__)

REQUIRED_VARS = ("BOT_TOKEN", "ADMIN_ID", "DATABASE_URL")
UNSUPPORTED_DSN_PARAMS = {"channel_binding"}  # added by Neon, rejected by asyncpg


@dataclass(frozen=True)
class Settings:
    bot_token: str
    admin_id: int
    database_url: str
    check_interval: int
    drop_percent: int
    reminder_hours: int
    stats_flush_interval: int
    neon_api_key: str
    neon_project_id: str
    compute_limit_hours: int
    compute_metric: str


def _clean_dsn(dsn: str) -> str:
    parts = urlsplit(dsn)
    query = [(k, v) for k, v in parse_qsl(parts.query) if k not in UNSUPPORTED_DSN_PARAMS]
    return urlunsplit(parts._replace(query=urlencode(query)))


def _int_env(name: str, default: int, minimum: int) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        logger.error("%s must be a whole number", name)
        sys.exit(1)
    if value < minimum:
        logger.error("%s must be at least %s", name, minimum)
        sys.exit(1)
    return value


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    load_dotenv()
    missing = [n for n in REQUIRED_VARS if not os.getenv(n, "").strip()]
    if missing:
        logger.error("Missing required environment variables: %s", ", ".join(missing))
        sys.exit(1)
    try:
        admin_id = int(os.environ["ADMIN_ID"].strip())
    except ValueError:
        logger.error("ADMIN_ID must be a numeric Telegram user ID")
        sys.exit(1)
    dsn = os.environ["DATABASE_URL"].strip()
    if not dsn.startswith(("postgres://", "postgresql://")):
        logger.error("DATABASE_URL must be a PostgreSQL connection string")
        sys.exit(1)
    metric = os.getenv("COMPUTE_METRIC", "compute").strip().lower() or "compute"
    if metric not in ("compute", "active"):
        logger.error("COMPUTE_METRIC must be 'compute' or 'active'")
        sys.exit(1)
    return Settings(
        bot_token=os.environ["BOT_TOKEN"].strip(),
        admin_id=admin_id,
        database_url=_clean_dsn(dsn),
        check_interval=_int_env("CHECK_INTERVAL", 300, 60),
        drop_percent=_int_env("DROP_PERCENT", 20, 1),
        reminder_hours=_int_env("REMINDER_HOURS", 6, 1),
        stats_flush_interval=_int_env("STATS_FLUSH_INTERVAL", 300, 20),
        neon_api_key=os.getenv("NEON_API_KEY", "").strip(),
        neon_project_id=os.getenv("NEON_PROJECT_ID", "").strip(),
        compute_limit_hours=_int_env("COMPUTE_LIMIT_HOURS", 100, 1),
        compute_metric=metric,
    )
