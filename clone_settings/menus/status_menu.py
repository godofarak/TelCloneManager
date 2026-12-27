"""Status menu — active loops and mirror state."""

__TCM_FILE_HASH__ = "clone_settings__menus__status_menu00004"


from ..utils.keyboards import make_inline_keyboard
from state_persistence import get_all_loops


async def build_status_text(automation) -> str:
    """Build status text with loop chat names resolved through Telegram."""
    active_loops = list(getattr(automation.loops, "active", {}).keys())
    saved_loops = get_all_loops()
    mirror = "ON ✅" if automation.mirror_mode else "OFF ❌"

    lines = [
        "📊 **Status**",
        "━━━━━━━━━━━━━━━━━━━━━━━━━━━",
        "",
        f"🔄 **Loops:** {len(active_loops)} active / {len(saved_loops)} saved",
        f"🪞 **Mirror:** {mirror}",
    ]

    if not saved_loops:
        lines.append("\nNo saved loops.")
        return "\n".join(lines)

    active_keys = {tuple(key[:2]) for key in active_loops}
    lines.append("\n**Saved Loop Checkpoints:**")
    main_client = getattr(automation, "main_client", None)
    for info in saved_loops.values():
        chat_id = info.get("chat_id")
        text = info.get("text", "")
        key = (chat_id, text)
        is_active = key in active_keys
        chat_name = str(chat_id)
        if main_client is not None:
            try:
                entity = await main_client.get_entity(chat_id)
                chat_name = (
                    getattr(entity, "title", None)
                    or getattr(entity, "first_name", None)
                    or getattr(entity, "username", None)
                    or str(chat_id)
                )
            except Exception:
                pass
        phase = info.get("phase", "saved")
        iteration = int(info.get("iteration", 0) or 0)
        next_sender = int(info.get("next_sender_index", 0) or 0) + 1
        state = "active" if is_active else "saved / waiting to resume"
        lines.append(
            f'"{text}" | {chat_name} | {state} | '
            f"iteration {iteration} | {phase} | next sender #{next_sender}"
        )

    return "\n".join(lines)


async def build_status_menu(automation):
    """Build status menu with refresh and main-menu navigation."""
    text = await build_status_text(automation)
    keyboard = make_inline_keyboard([
        [("Refresh🌀", "status:refresh"), ("Main Menu〽️", "menu:main")],
    ])
    return text, keyboard
