"""Best-effort chat age: the date of the earliest post that can still be read.

Telegram does not expose a chat's creation date to bots. This probe forwards the earliest message
ids (1, 2, 3 ...) to the admin's private chat with notifications off, reads the ORIGINAL post date
from the forward header, then deletes the forwarded copy at once. The first readable post gives a
lower bound: the chat is at least that old. Chats with "restrict saving content" cannot be probed.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from typing import Optional

from aiogram import Bot
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramRetryAfter,
)

logger = logging.getLogger(__name__)

MAX_PROBE = 40        # how many early message ids to try
PROBE_PAUSE = 0.15


async def probe_first_post(bot: Bot, chat_id: int, admin_id: int) -> Optional[datetime]:
    for message_id in range(1, MAX_PROBE + 1):
        forwarded = None
        for _ in range(3):
            try:
                forwarded = await bot.forward_message(
                    chat_id=admin_id, from_chat_id=chat_id, message_id=message_id, disable_notification=True
                )
                break
            except TelegramRetryAfter as exc:
                await asyncio.sleep(exc.retry_after + 1)
            except TelegramForbiddenError:
                return None                    # no access to the chat (or admin DM closed)
            except TelegramBadRequest:
                break                          # deleted / service message: try the next id
            except TelegramAPIError:
                return None
        if forwarded is not None:
            origin = forwarded.forward_origin
            found = getattr(origin, "date", None)
            try:
                await bot.delete_message(admin_id, forwarded.message_id)
            except TelegramAPIError:
                logger.debug("Could not delete the probe forward", exc_info=True)
            if found is not None:
                return found
        await asyncio.sleep(PROBE_PAUSE)
    return None
