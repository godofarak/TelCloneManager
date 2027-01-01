"""
Entity resolution module.
Resolves Telegram entities by @username (global) or integer ID (cache).
"""

__TCM_FILE_HASH__ = "entity_resolver00003"


import asyncio
import logging
from typing import Optional, Union
from dataclasses import dataclass

from telethon import TelegramClient
from telethon.tl.types import User, Chat, Channel
from telethon.errors import (
    FloodWaitError,
    UsernameNotOccupiedError,
    UsernameInvalidError,
)

logger = logging.getLogger("TG-Auto")


@dataclass
class ChatTarget:
    """Resolution result for a target chat."""
    chat_id: int
    username: Optional[str] = None
    entity_type: str = "unknown"
    display_name: str = ""
    send_target: Union[str, int] = 0

    def __post_init__(self) -> None:
        if self.send_target == 0:
            self.send_target = self.username if self.username else self.chat_id

    @property
    def has_username(self) -> bool:
        return self.username is not None

    def __str__(self) -> str:
        return (
            f"ChatTarget(id={self.chat_id}, username={self.username!r}, "
            f"type={self.entity_type}, send_via={self.send_target!r})"
        )


def get_display_name(entity) -> str:
    if isinstance(entity, User):
        parts = [entity.first_name or "", entity.last_name or ""]
        return " ".join(p for p in parts if p).strip() or str(entity.id)
    if isinstance(entity, (Chat, Channel)):
        return getattr(entity, "title", str(entity.id))
    return str(getattr(entity, "id", "unknown"))


def classify_entity(entity) -> str:
    if isinstance(entity, User):
        return "user"
    if isinstance(entity, Channel):
        return "channel" if entity.broadcast else "supergroup"
    if isinstance(entity, Chat):
        return "group"
    return "unknown"


async def resolve_entity(
    client: TelegramClient,
    target: Union[str, int],
    session_name: str = "Unknown",
    silent: bool = False,
) -> Optional[object]:
    """
    Resolve entity by @username (global) or integer ID (cache).
    silent: if True, don't log resolution errors.
    """
    try:
        return await client.get_entity(target)
    except FloodWaitError as e:
        await asyncio.sleep(e.seconds + 1)
        try:
            return await client.get_entity(target)
        except Exception:
            return None
    except (UsernameNotOccupiedError, UsernameInvalidError) as e:
        if not silent:
            logger.error(f"[{session_name}] Invalid username {target!r}: {e}")
        return None
    except Exception as e:
        if not silent:
            logger.error(
                f"[{session_name}] Resolve {target!r}: {type(e).__name__}: {e}"
            )
        return None


async def auto_extract_chat_target(
    main_client: TelegramClient,
    event,
) -> ChatTarget:
    """Auto-extract best send-target from event chat."""
    chat_id = event.chat_id

    try:
        entity = await main_client.get_entity(chat_id)
    except Exception as e:
        logger.error(f"[RESOLVE] Main.get_entity({chat_id}) failed: {e}")
        return ChatTarget(
            chat_id=chat_id, entity_type="unknown",
            display_name=str(chat_id), send_target=chat_id,
        )

    raw_username = getattr(entity, "username", None)
    display_name = get_display_name(entity)
    entity_type = classify_entity(entity)

    if raw_username:
        formatted = f"@{raw_username}"
        logger.info(
            f"[RESOLVE] ✓ Username: {formatted} ({entity_type}: {display_name})"
        )
        return ChatTarget(
            chat_id=chat_id, username=formatted,
            entity_type=entity_type, display_name=display_name,
            send_target=formatted,
        )

    logger.warning(f"[RESOLVE] No username for '{display_name}' (ID={chat_id})")

    return ChatTarget(
        chat_id=chat_id, username=None, entity_type=entity_type,
        display_name=display_name, send_target=chat_id,
    )
