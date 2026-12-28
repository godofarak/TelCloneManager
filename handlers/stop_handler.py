"""Stop finite sends, persistent send loops, and all active send work."""

__TCM_FILE_HASH__ = "handlers__stop_handler00005"


import logging

from telethon import events

from command_parser import parse_stop_command, parse_stoploop_command
from loop_manager import make_loop_key
from state_persistence import (
    get_all_loops,
    unregister_all_bounded_sends,
    unregister_bounded_sends_for_text,
    unregister_loop,
)

logger = logging.getLogger("TG-Auto")


async def _edit_stop_command(event, text):
    try:
        await event.edit(text, parse_mode=None)
    except Exception:
        logger.warning("[STOP] Could not edit stop command", exc_info=True)


async def handle_stop_command(automation, event, raw):
    """Apply a stop command and edit that command with its result."""
    raw = (raw or "").strip()
    raw_lower = raw.casefold()
    from handlers.send_handler import cancel_active_send_tasks

    if raw_lower == "stopall":
        all_keys = set(automation.loops.active)
        all_keys.update(
            (info.get("chat_id"), info.get("text"))
            for info in get_all_loops().values()
            if info.get("chat_id") is not None and info.get("text") is not None
        )
        tracked_count = await cancel_active_send_tasks()
        loop_count = await automation.loops.cancel_all()
        for key in all_keys:
            try:
                unregister_loop(key[0], key[1])
            except Exception:
                logger.warning(
                    "[STOPALL] Could not remove saved loop %s",
                    key,
                    exc_info=True,
                )
        bounded_count = unregister_all_bounded_sends()
        count = max(tracked_count, loop_count)
        await _edit_stop_command(
            event,
            f"Stopped {count} active send or loop job(s).",
        )
        logger.info(
            "[STOPALL] Stopped %s tracked/loop task(s), cleared %s saved send job(s)",
            count,
            bounded_count,
        )
        return True

    loop_text = parse_stoploop_command(raw)
    if loop_text is not None:
        key = make_loop_key(event.chat_id, loop_text)
        from_loop_registry = await automation.loops.cancel_exact(key)
        from_tracker = await cancel_active_send_tasks(
            event.chat_id, loop_text, kinds={"loop"}
        )
        try:
            unregister_loop(event.chat_id, loop_text)
        except Exception:
            logger.warning(
                "[STOP] Could not remove saved loop for %r",
                loop_text,
                exc_info=True,
            )
        stopped = from_tracker + int(from_loop_registry)
        result = (
            f'Stopped loop "{loop_text}".'
            if stopped
            else f'No active loop for "{loop_text}".'
        )
        await _edit_stop_command(event, result)
        return True

    send_text = parse_stop_command(raw)
    if send_text is not None:
        stopped = await cancel_active_send_tasks(
            event.chat_id, send_text, kinds={"finite"}
        )
        removed_saved = unregister_bounded_sends_for_text(
            event.chat_id, send_text
        )
        if stopped or removed_saved:
            result = (
                f'Stopped sending "{send_text}". '
                "No more messages will be sent by this job."
            )
        else:
            result = f'No active send job for "{send_text}".'
        await _edit_stop_command(event, result)
        return True

    await _edit_stop_command(
        event,
        'Use stop "TEXT", stoploop "TEXT", or stopall.',
    )
    return False


def register_stop_handler(automation):
    aid = automation._admin_user_id

    @automation.main_client.on(events.NewMessage(
        pattern=r"(?i)^(?:stop|stoploop)\b|^stopall$",
        from_users=aid,
    ))
    async def _stop(event):
        if not automation.is_admin(event):
            return
        await handle_stop_command(automation, event, event.raw_text)
