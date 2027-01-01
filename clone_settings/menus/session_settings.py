"""Session management menus."""

__TCM_FILE_HASH__ = "clone_settings__menus__session_settings00003"


from ..utils.keyboards import make_inline_keyboard


PAGE_SIZE = 10


def _slots():
    from session_manager import list_session_slots
    return list_session_slots()


def _status_counts(slots):
    import os
    from session_manager import load_state

    invalid_names = set(load_state().get("invalid_sessions", []))
    active = []
    disabled = []
    invalid = []
    for slot in slots:
        try:
            empty = os.path.getsize(slot["path"]) == 0
        except OSError:
            empty = True
        if slot["name"] in invalid_names or empty:
            invalid.append(slot["number"])
        elif slot["active"]:
            active.append(slot["number"])
        else:
            disabled.append(slot["number"])
    return active, disabled, invalid


def _format_ranges(numbers):
    numbers = sorted(set(numbers))
    if not numbers:
        return "None"
    ranges = []
    start = previous = numbers[0]
    for number in numbers[1:]:
        if number == previous + 1:
            previous = number
            continue
        ranges.append(str(start) if start == previous else f"{start}-{previous}")
        start = previous = number
    ranges.append(str(start) if start == previous else f"{start}-{previous}")
    return ", ".join(ranges)


def _main_identity(automation):
    from config import MAIN_SESSION_NAME
    from session_manager import get_session_info

    info = get_session_info(MAIN_SESSION_NAME)
    user_id = info.get("user_id") or getattr(automation, "_admin_user_id", None)
    client = getattr(automation, "main_client", None)
    connected = bool(client and client.is_connected())
    return user_id, connected


def build_session_settings(automation, user_id=None, page=1):
    slots = _slots()
    active, disabled, invalid = _status_counts(slots)
    main_id, main_online = _main_identity(automation)
    online_clones = sum(
        1 for client in getattr(automation, "clone_clients", [])
        if client.is_connected()
    )
    text = "\n".join([
        "🔐 Session Settings",
        "━━━━━━━━━━━━━━━━━━━━",
        "",
        f"Main account: {'🟢 Online' if main_online else '⚪ Offline'}",
        f"Main ID: {main_id if main_id is not None else 'Unknown'}",
        "",
        f"Clone sessions: {len(slots)}",
        f"Online: {online_clones} | Enabled: {len(active)} | Disabled: {len(disabled)} | Repair: {len(invalid)}",
        "",
        "Choose a session task:",
    ])
    keyboard = make_inline_keyboard([
        [
            ("Clone Sessions", "session:list:1"),
            ("Session Status", "session:activation_status"),
        ],
        [
            ("Add Session", "session:add_session"),
            ("Repair Sessions", "session:repair"),
        ],
        [("Main Menu〽️", "menu:main")],
    ])
    return text, keyboard


def build_clone_session_list(page=1):
    slots = _slots()
    active, disabled, invalid = _status_counts(slots)
    page_count = max(1, (len(slots) + PAGE_SIZE - 1) // PAGE_SIZE)
    page = min(max(1, int(page)), page_count)
    start = (page - 1) * PAGE_SIZE
    visible = slots[start:start + PAGE_SIZE]
    rows = []
    invalid_set = set(invalid)
    for slot in visible:
        number = slot["number"]
        if number in invalid_set:
            rows.append([(f"⚠️ Clone{number} · Needs repair", "session:repair")])
        elif slot["active"]:
            rows.append([
                (f"🟢 Clone{number} · Disable", f"session:toggle_prompt:{number}:{page}")
            ])
        else:
            rows.append([
                (f"⚪ Clone{number} · Enable", f"session:toggle_prompt:{number}:{page}")
            ])

    nav = []
    if page > 1:
        nav.append(("◀️ Back", f"session:list:{page - 1}"))
    nav.append((f"{page}/{page_count}", f"session:list:{page}"))
    if page < page_count:
        nav.append(("Next ▶️", f"session:list:{page + 1}"))
    rows.append(nav)
    rows.append([
        ("Session Settings", "menu:session_settings"),
        ("Main Menu〽️", "menu:main"),
    ])

    text = "\n".join([
        "🧩 Clone Sessions",
        "━━━━━━━━━━━━━━━━━━━━",
        f"Page {page}/{page_count} · {len(slots)} total",
        f"Enabled: {len(active)} · Disabled: {len(disabled)} · Needs repair: {len(invalid)}",
        "",
        "Select a clone to enable or disable it:",
    ])
    return text, make_inline_keyboard(rows)


def build_activation_status():
    slots = _slots()
    active, disabled, invalid = _status_counts(slots)
    text = "\n".join([
        "📊 Session Status",
        "━━━━━━━━━━━━━━━━━━━━",
        f"Total: {len(slots)}",
        f"Enabled: {len(active)}",
        f"Disabled: {len(disabled)}",
        f"Needs repair: {len(invalid)}",
        "",
        f"Enabled clones: {_format_ranges(active)}",
        f"Disabled clones: {_format_ranges(disabled)}",
        f"Repair required: {_format_ranges(invalid)}",
    ])
    return text, make_inline_keyboard([
        [("Refresh", "session:activation_status"), ("Clone Sessions", "session:list:1")],
        [("Session Settings", "menu:session_settings"), ("Main Menu〽️", "menu:main")],
    ])


def build_session_confirmation(number, enabled, page=1):
    action = "disable" if enabled else "enable"
    name = f"Clone{number}" if enabled else f"disabled{number}"
    text = f"{action.title()} {name}?\n\nThe session file will be kept."
    keyboard = make_inline_keyboard([[
        ("Confirm", f"session:confirm:{number}:{action}:{page}"),
        ("Cancel", f"session:list:{page}"),
    ]])
    return text, keyboard


def build_activation_choice(number, new_number):
    text = (
        f"Enable disabled{number}?\n\n"
        "Choose the original slot or assign the next slot."
    )
    return text, make_inline_keyboard([
        [
            (f"Clone{number}", f"session:enable:{number}:{number}"),
            (f"Clone{new_number}", f"session:enable:{number}:{new_number}"),
        ],
        [("Cancel", "session:cancel")],
    ])


def build_repair_confirmation():
    return (
        "Repair Sessions\n\nThis checks saved sessions and removes invalid clone session files. Continue?",
        make_inline_keyboard([[
            ("Confirm Repair", "session:repair:confirm"),
            ("Cancel", "session:repair:cancel"),
        ]]),
    )


def build_commander_menu():
    from commander_manager import active_name, display_name, list_commanders

    names = [name for name in list_commanders() if name != active_name()]
    rows = []
    for index in range(0, len(names), 2):
        rows.append([
            (display_name(name), f"session:commander:set:{name}")
            for name in names[index:index + 2]
        ])
    rows.append([("Session Settings", "menu:session_settings")])
    return (
        "Choose a main account\n\n"
        f"Current: {display_name(active_name()) if active_name() else 'None'}",
        make_inline_keyboard(rows),
    )


def build_add_session_menu():
    return (
        "Add a session\n\nChoose the account type:",
        make_inline_keyboard([
            [("Main Account", "session:create:main"), ("Clone Account", "session:create:clone")],
            [("Session Settings", "menu:session_settings")],
        ]),
    )
