"""Send admin-composed posts to chats through the bot (copy keeps media, captions and formatting)."""
from __future__ import annotations

import asyncio
import logging
from typing import Awaitable, Callable, Optional

from aiogram import Bot
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramMigrateToChat,
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramServerError,
)

import stats

logger = logging.getLogger(__name__)

SEND_PAUSE = 0.6  # seconds between destinations (Telegram allows ~20 msgs/min per group)


def _clean(text: Optional[str]) -> str:
    return (text or "unknown error").replace("Bad Request: ", "").replace("Forbidden: ", "")[:120]


async def send_to(bot: Bot, from_chat_id: int, chat_id: int, message_ids: list[int], silent: bool) -> Optional[str]:
    """Copy the admin's messages into one chat. Returns None on success, else a short reason."""
    for _ in range(3):
        try:
            await bot.copy_messages(
                chat_id=chat_id, from_chat_id=from_chat_id, message_ids=message_ids, disable_notification=silent
            )
            stats.record(chat_id, "posts", len(message_ids))  # the bot never receives its own messages
            return None
        except TelegramRetryAfter as exc:
            await asyncio.sleep(exc.retry_after + 1)
        except TelegramMigrateToChat as exc:
            return f"group was upgraded (new id {exc.migrate_to_chat_id}) - run a check"
        except TelegramForbiddenError as exc:
            return f"bot cannot post here ({_clean(exc.message)})"
        except TelegramBadRequest as exc:
            return _clean(exc.message)
        except (TelegramNetworkError, TelegramServerError):
            await asyncio.sleep(2)
    return "Telegram did not respond - try again"


async def broadcast(
    bot: Bot,
    from_chat_id: int,
    targets: list[tuple[int, str]],
    message_ids: list[int],
    silent: bool,
    on_progress: Optional[Callable[[int], Awaitable[None]]] = None,
) -> tuple[list[str], list[tuple[str, str]]]:
    """Send to every (chat_id, title). Returns (ok_titles, [(title, reason), ...])."""
    ok: list[str] = []
    failed: list[tuple[str, str]] = []
    for index, (chat_id, title) in enumerate(targets, 1):
        reason = await send_to(bot, from_chat_id, chat_id, message_ids, silent)
        if reason is None:
            ok.append(title)
        else:
            failed.append((title, reason))
            logger.info("Send to %s failed: %s", chat_id, reason)
        if on_progress is not None:
            try:
                await on_progress(index)
            except Exception:
                logger.debug("Progress callback failed", exc_info=True)
        await asyncio.sleep(SEND_PAUSE)
    return ok, failed
