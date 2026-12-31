__TCM_FILE_HASH__ = "clone_settings__actions__report_actions00001"

import re
from telethon import functions, types
from ..utils.keyboards import make_inline_keyboard

_states = {}
_LINK = re.compile(r"^https?://t\.me/(?:c/(?P<c>\d+)|(?P<u>[A-Za-z0-9_]+)/(?P<m>\d+))/?$")

def _link(value):
    m = _LINK.match(value.strip())
    if not m:
        raise ValueError("Send a valid Telegram message link.")
    return (int("-100" + m.group("c")) if m.group("c") else m.group("u"), int(m.group("m")))

def _keyboard(options):
    rows = [[(label, f"report:option:{i}")] for i, label in enumerate(options)]
    rows.append([("Cancel", "report:cancel")])
    return make_inline_keyboard(rows)

async def _show(event, text, keyboard=None):
    if getattr(event, "_query", None) is not None:
        return await event.edit(text, buttons=keyboard)
    return await event.reply(text, buttons=keyboard)

async def _request(state, option=b"", message=""):
    result = await state["client"](functions.messages.ReportRequest(
        peer=state["peer"], id=[state["message_id"]], option=option, message=message
    ))
    state["result"] = result
    return result

def _options(result):
    return [getattr(item, "text", "Option") for item in getattr(result, "options", [])]

async def begin(event, automation, user_id, clone_index, link):
    clients = getattr(automation, "clone_clients", [])
    if clone_index < 1 or clone_index > len(clients):
        raise ValueError("Clone number not found.")
    peer, message_id = _link(link)
    client = clients[clone_index - 1]
    state = {"client": client, "peer": peer, "message_id": message_id, "clone": clone_index, "link": link}
    try:
        state["peer"] = await client.get_entity(peer)
    except Exception as exc:
        raise ValueError(f"Could not resolve the message link: {exc}")
    result = await _request(state)
    _states[user_id] = state
    if isinstance(result, types.ReportResultChooseOption):
        labels = _options(result)
        from clone_settings.callback_handler import set_pending_input
        set_pending_input(user_id, "report:select", {})
        await _show(event, f"Clone {clone_index} report options:\nSend a clone number to switch, or choose an option.", _keyboard(labels))
    elif isinstance(result, types.ReportResultAddComment):
        from clone_settings.callback_handler import set_pending_input
        set_pending_input(user_id, "report:comment", {})
        await _show(event, f"Clone {clone_index}: send the report explanation.")
    else:
        await _show(event, f"Clone {clone_index}: report completed.", make_inline_keyboard([[("Action", "menu:action")]]))

async def open_report(event, automation):
    from clone_settings.callback_handler import set_pending_input
    set_pending_input(event.sender_id, "report:link", {"clone": 1})
    await _show(event, "Report: send the Telegram message link. Default clone: 1.", make_inline_keyboard([[("Cancel", "report:cancel")]]))

async def handle_callback(event, data, automation):
    user_id = event.sender_id
    if data == "report:cancel":
        _states.pop(user_id, None)
        from clone_settings.callback_handler import clear_pending_input
        clear_pending_input(user_id)
        await event.edit("Report cancelled.", buttons=make_inline_keyboard([[("Action", "menu:action")]]))
        await event.answer()
        return True
    if not data.startswith("report:option:"):
        return False
    state = _states.get(user_id)
    if not state or not isinstance(state.get("result"), types.ReportResultChooseOption):
        await event.answer("Report session expired.", alert=True)
        return True
    index = int(data.rsplit(":", 1)[1])
    options = state["result"].options
    if index < 0 or index >= len(options):
        await event.answer("Invalid report option.", alert=True)
        return True
    state["option"] = options[index].option
    result = await _request(state, state["option"])
    if isinstance(result, types.ReportResultChooseOption):
        from clone_settings.callback_handler import set_pending_input
        set_pending_input(user_id, "report:select", {})
        await _show(event, f"Clone {state['clone']} report options:", _keyboard(_options(result)))
    elif isinstance(result, types.ReportResultAddComment):
        from clone_settings.callback_handler import set_pending_input
        set_pending_input(user_id, "report:comment", {})
        await _show(event, f"Clone {state['clone']}: send the report explanation.")
    else:
        from clone_settings.callback_handler import clear_pending_input
        clear_pending_input(user_id)
        await _show(event, f"Clone {state['clone']}: report completed.", make_inline_keyboard([[("Next clone", "action:report:open"), ("Action", "menu:action")]]))
    await event.answer()
    return True

async def handle_text(event, pending, automation):
    user_id = event.sender_id
    text = (event.raw_text or "").strip()
    if pending["type"] == "report:link":
        await begin(event, automation, user_id, int(pending.get("data", {}).get("clone", 1)), text)
        return True
    if pending["type"] == "report:select":
        if not text.isdigit():
            await event.reply("Send a clone number or choose a report option.")
            return True
        state = _states.get(user_id)
        if not state:
            await event.reply("Report session expired.")
            return True
        await begin(event, automation, user_id, int(text), state["link"])
        return True
    if pending["type"] == "report:comment":
        state = _states.get(user_id)
        if not state:
            await event.reply("Report session expired.")
            return True
        result = await _request(state, state.get("option", b""), text)
        from clone_settings.callback_handler import clear_pending_input
        clear_pending_input(user_id)
        await event.reply(f"Clone {state['clone']}: report completed.")
        return True
    return False
