"""Clone membership listing and selective join/leave actions."""

__TCM_FILE_HASH__ = "clone_settings__actions__all_actions00006"

import asyncio
import html
import logging
import re
import socket

from telethon.errors import (
    FloodWaitError,
    UserAlreadyParticipantError,
    UserNotParticipantError,
)
from telethon.tl.functions.channels import (
    GetFullChannelRequest,
    JoinChannelRequest,
    LeaveChannelRequest,
)
from telethon.tl.functions.messages import (
    DeleteChatUserRequest,
    GetFullChatRequest,
    ImportChatInviteRequest,
)
from telethon.tl.types import Channel, Chat, PeerChannel, PeerChat

from config import BRIDGE_GROUP
from progress_bar import build_progress_bar
from ..utils.keyboards import make_inline_keyboard

PAGE_SIZE = 5
_IGNORED_MEMBERSHIP_CHAT_IDS = {-5217418244}
_reports = {}
_selected_actions = {}
_selection_pages = {}
_running_actions = set()
logger = logging.getLogger("CloneManager")
_NETWORK_RETRY_DELAY = 5
_NETWORK_PROBE_TIMEOUT = 5
_JOIN_LINK_RE = re.compile(
    r"https?://t\.me/(?:joinchat/|\+)[A-Za-z0-9_-]+|"
    r"https?://t\.me/[A-Za-z][A-Za-z0-9_]{3,}",
    re.IGNORECASE,
)


def _chat_key(entity):
    return type(entity).__name__, int(entity.id)


def _chat_id(entity):
    if isinstance(entity, Channel):
        return f"-100{entity.id}"
    return f"-{entity.id}"


def _is_bridge_entity(entity):
    if BRIDGE_GROUP is None:
        return False
    try:
        return int(_chat_id(entity)) == int(BRIDGE_GROUP)
    except (AttributeError, TypeError, ValueError):
        return False


def _is_invalid_membership_entity(entity):
    if not isinstance(entity, (Chat, Channel)):
        return True
    if getattr(entity, "deleted", False) or getattr(entity, "bot", False):
        return True
    if getattr(entity, "left", False) or getattr(entity, "kicked", False):
        return True
    if isinstance(entity, Chat) and (
        getattr(entity, "deactivated", False)
        or getattr(entity, "migrated_to", None)
    ):
        return True
    try:
        return int(_chat_id(entity)) in _IGNORED_MEMBERSHIP_CHAT_IDS
    except (AttributeError, TypeError, ValueError):
        return True


def _is_group_or_channel_dialog(dialog):
    entity = getattr(dialog, "entity", None)
    if _is_invalid_membership_entity(entity):
        return False
    peer = getattr(dialog, "peer", None)
    if peer is None:
        return True
    return (
        isinstance(peer, PeerChat) and isinstance(entity, Chat)
    ) or (
        isinstance(peer, PeerChannel) and isinstance(entity, Channel)
    )


def _clone_number(name, fallback):
    match = re.search(r"(\d+)$", str(name))
    return int(match.group(1)) if match else fallback


def _clone_records(automation):
    clients = list(getattr(automation, "clone_clients", []))
    names = list(getattr(automation, "clone_names", []))
    for position, client in enumerate(clients, start=1):
        name = names[position - 1] if position <= len(names) else f"Clone{position}"
        yield _clone_number(name, position), client, name


def _format_clone_numbers(numbers):
    values = sorted(set(numbers))
    if not values:
        return "None"
    result = []
    start = previous = values[0]
    for number in values[1:]:
        if number == previous + 1:
            previous = number
            continue
        result.append(
            f"Clone{start}-{previous}" if previous > start else f"Clone{start}"
        )
        start = previous = number
    result.append(f"{start}-{previous}" if previous > start else f"{previous}")
    first = result[0]
    return first + (" " + " ".join(result[1:]) if len(result) > 1 else "")


def _invite_hash(link):
    match = re.search(r"t\.me/(?:joinchat/|\+)([A-Za-z0-9_-]+)", link)
    return match.group(1) if match else None


def _join_link_from_about(about):
    for match in _JOIN_LINK_RE.findall(about or ""):
        if _invite_hash(match):
            return match
    return None


def _is_transient_network_error(exc):
    if isinstance(exc, (OSError, ConnectionError, asyncio.TimeoutError, socket.timeout)):
        return True
    name = type(exc).__name__.lower()
    return any(
        marker in name
        for marker in ("timeout", "connection", "network", "server", "rpc")
    )


async def _wait_for_telegram_connection():
    while True:
        writer = None
        try:
            _, writer = await asyncio.wait_for(
                asyncio.open_connection("api.telegram.org", 443),
                timeout=_NETWORK_PROBE_TIMEOUT,
            )
            return
        except (OSError, asyncio.TimeoutError):
            await asyncio.sleep(_NETWORK_RETRY_DELAY)
        finally:
            if writer is not None:
                writer.close()
                try:
                    await writer.wait_closed()
                except OSError:
                    pass


async def _run_membership_request(request, on_retry=None):
    while True:
        try:
            return await asyncio.wait_for(request(), timeout=30)
        except Exception as exc:
            if not _is_transient_network_error(exc):
                raise
            logger.warning(
                "[MEMBERSHIP] Telegram connection unavailable; retrying after reconnect"
            )
            if on_retry is not None:
                try:
                    await on_retry()
                except Exception:
                    logger.debug(
                        "[MEMBERSHIP] Could not update reconnect status",
                        exc_info=True,
                    )
            await _wait_for_telegram_connection()


async def _find_join_link(client, entity):
    username = getattr(entity, "username", None)
    if username:
        return f"https://t.me/{username}"
    try:
        if isinstance(entity, Channel):
            full = await client(GetFullChannelRequest(entity))
        elif isinstance(entity, Chat):
            full = await client(GetFullChatRequest(entity.id))
        else:
            return None
        about = getattr(getattr(full, "full_chat", None), "about", "")
        return _join_link_from_about(about)
    except Exception:
        return None


def _selected_for(user_id):
    return _selected_actions.setdefault(user_id, {})


def has_selected_membership_actions(user_id):
    return bool(_selected_actions.get(user_id))


async def scan_memberships(automation, progress=None):
    memberships = {}
    clone_records = list(_clone_records(automation))
    total = len(clone_records)
    for position, (clone_index, client, name) in enumerate(clone_records):
        dialogs_seen = 0
        if progress is not None:
            progress.update({
                "done": position,
                "current": name,
                "dialogs": 0,
            })
        try:
            async for dialog in client.iter_dialogs():
                dialogs_seen += 1
                if progress is not None:
                    progress["dialogs"] = dialogs_seen
                entity = dialog.entity
                if not _is_group_or_channel_dialog(dialog):
                    continue
                if _is_bridge_entity(entity):
                    continue
                key = _chat_key(entity)
                item = memberships.setdefault(
                    key,
                    {
                        "entity": entity,
                        "client": client,
                        "title": getattr(entity, "title", str(entity.id)),
                        "clones": [],
                        "clone_entities": {},
                        "join_link": None,
                    },
                )
                if clone_index not in item["clones"]:
                    item["clones"].append(clone_index)
                    item["clone_entities"][clone_index] = entity
        except Exception as exc:
            logger.warning(
                "[MEMBERSHIP] %s scan failed: %s",
                name,
                type(exc).__name__,
                exc_info=True,
            )
            if progress is not None:
                progress.setdefault("completed", []).append(
                    f"{name}: unavailable ({type(exc).__name__})"
                )
        else:
            if progress is not None:
                progress.setdefault("completed", []).append(
                    f"{name}: checked {dialogs_seen} dialogs"
                )
        if progress is not None:
            progress.update({
                "done": position + 1,
                "current": None,
                "dialogs": 0,
            })

    main_client = getattr(automation, "main_client", None)
    if main_client is not None:
        if progress is not None:
            progress.update({
                "done": total,
                "current": "Main",
                "dialogs": 0,
            })
        try:
            async for dialog in main_client.iter_dialogs():
                if progress is not None:
                    progress["dialogs"] += 1
                entity = dialog.entity
                if not _is_group_or_channel_dialog(dialog):
                    continue
                if _is_bridge_entity(entity):
                    continue
                item = memberships.get(_chat_key(entity))
                if item is not None:
                    item["main_member"] = True
        except Exception:
            logger.warning(
                "[MEMBERSHIP] Main account dialog scan failed",
                exc_info=True,
            )
        if progress is not None:
            progress["current"] = None

    items = sorted(memberships.values(), key=lambda item: str(item["title"]).lower())
    for item in items:
        item["clones"].sort()
        item["join_link"] = await _find_join_link(item["client"], item["entity"])
    return items


def _render_item(item, number, total_clones):
    title = html.escape(str(item["title"]))
    if item.get("join_link"):
        title = f'<a href="{html.escape(item["join_link"], quote=True)}">{title}</a>'
    member_count = len(item["clones"])
    if total_clones > 0 and member_count == total_clones:
        membership = "All clone"
    else:
        membership = (
            f"{html.escape(_format_clone_numbers(item['clones']))} "
            f"({member_count} clones)"
        )
    if item.get("main_member"):
        membership += " +me"
    return (
        f"{number}. {title} | <code>{html.escape(_chat_id(item['entity']))}</code> | "
        f"{membership}"
    )


def _report_keyboard(items, page, total_clones, user_id=None):
    total_pages = max(1, (len(items) + PAGE_SIZE - 1) // PAGE_SIZE)
    page = max(1, min(page, total_pages))
    start = (page - 1) * PAGE_SIZE
    rows = []
    selections = _selected_actions.get(user_id, {})
    for offset, item in enumerate(items[start:start + PAGE_SIZE], start=1):
        number = start + offset
        row = [(str(number), "noop")]
        if item["clones"]:
            selected = selections.get(number - 1) == "left"
            label = "Left🔻"
            row.append((label, f"all:left:{page}:{number - 1}", "primary")
                       if selected else (label, f"all:left:{page}:{number - 1}"))
        if item.get("join_link") and len(item["clones"]) < total_clones:
            selected = selections.get(number - 1) == "join"
            label = "Join🔺"
            row.append((label, f"all:join:{page}:{number - 1}", "primary")
                       if selected else (label, f"all:join:{page}:{number - 1}"))
        rows.append(row)
    navigation = []
    if page > 1:
        navigation.append(("Back", f"all:page:{page - 1}"))
    else:
        navigation.append(("Back", "menu:main"))
    navigation.append((f"{page}/{total_pages}", "noop"))
    if page < total_pages:
        navigation.append(("Next", f"all:page:{page + 1}"))
    rows.append(navigation)
    if selections:
        rows.append([("Action", "all:action:open", "primary")])
    rows.append([("Main Menu〽️", "menu:main")])
    return make_inline_keyboard(rows)


def render_report(items, page, total_clones, user_id=None):
    selection_count = len(_selected_actions.get(user_id, {}))
    if not items:
        text = (
            f"Total clones: {total_clones}\n"
            "Groups/channels and clone memberships:\n\n"
            "No groups or channels found."
        )
    else:
        start = (page - 1) * PAGE_SIZE
        visible = items[start:start + PAGE_SIZE]
        lines = [
            f"Total clones: {total_clones}",
            "Groups/channels and clone memberships:",
            "",
        ]
        if selection_count:
            lines.insert(1, f"Selected actions: {selection_count}")
        body_lines = []
        selections = _selected_actions.get(user_id, {})
        for index, item in enumerate(visible):
            item_index = start + index
            if index:
                body_lines.append("----------------------")
            body_lines.append(
                _render_item(item, item_index + 1, total_clones)
            )
            action = selections.get(item_index)
            if action == "left":
                body_lines.append("Left🔻")
            elif action == "join":
                body_lines.append("Join🔺")
        body = "\n".join(body_lines)
        text = "\n".join(lines) + body
    return text, _report_keyboard(items, page, total_clones, user_id)


def _prompt_keyboard(action):
    label = "Join All clones💠" if action == "join" else "Left All clones🔻"
    return make_inline_keyboard([
        [(label, f"all:{action}_all")],
        [("Cancel🚫", "all:cancel")],
    ])


def _prompt_text(action, total):
    return (
        f"Active clones: {total}\n"
        "Use the buttons below or:\n"
        "Send clone number(s) in one of these formats:\n"
        "1\n"
        "1-5\n"
        "1-7 , 9 , 15\n"
        "These are clone account numbers, not group numbers."
    )


async def _edit_callback(event, text, keyboard):
    query = getattr(event, "_query", None)
    message = getattr(query, "message", None) if query else None
    if message is not None:
        return await message.edit_text(
            text, reply_markup=keyboard, parse_mode="HTML"
        )
    return await event.edit(text, buttons=keyboard)


def _membership_scan_text(progress, frame):
    total = int(progress.get("total", 0))
    done = int(progress.get("done", 0))
    percent = int(done * 100 / total) if total else 100
    lines = [
        f"Checking clone memberships{'.' * (frame % 4)}",
        f"{build_progress_bar(percent, 100)}  {done}/{total} clones checked",
    ]
    current = progress.get("current")
    if current:
        dialogs = int(progress.get("dialogs", 0))
        lines.extend(["", f"{current}: checking ({dialogs} dialogs scanned)"])
    completed = progress.get("completed", [])
    if completed:
        lines.append("")
        lines.extend(completed)
    return "\n".join(lines)


async def _animate_membership_scan(event, progress):
    frame = 0
    while True:
        try:
            await _edit_callback(
                event,
                _membership_scan_text(progress, frame),
                None,
            )
        except Exception:
            logger.debug("[MEMBERSHIP] Progress animation stopped", exc_info=True)
            return
        frame += 1
        await asyncio.sleep(0.8)


async def _scan_with_progress(event, automation):
    total = len(list(_clone_records(automation)))
    progress = {
        "total": total,
        "done": 0,
        "current": None,
        "dialogs": 0,
        "completed": [],
    }
    animation = asyncio.create_task(_animate_membership_scan(event, progress))
    try:
        return await scan_memberships(automation, progress)
    finally:
        animation.cancel()
        await asyncio.gather(animation, return_exceptions=True)


def _action_confirmation_keyboard(page):
    return make_inline_keyboard([[
        ("Yes", f"all:action:yes:{page}", "success"),
        ("No", f"all:action:no:{page}", "danger"),
    ]])


def _main_menu_confirmation_keyboard():
    return make_inline_keyboard([[
        ("Yes", "all:main:yes", "success"),
        ("No", "all:main:no", "danger"),
    ]])


async def confirm_main_menu_exit(event):
    user_id = event.sender_id
    if not has_selected_membership_actions(user_id):
        return False
    await _edit_callback(
        event,
        "You are going to the main menu. Are you sure?",
        _main_menu_confirmation_keyboard(),
    )
    await event.answer()
    return True


async def _answer_new_message(event, text, keyboard):
    answer = getattr(event, "answer", None)
    if callable(answer):
        return await answer(text, reply_markup=keyboard, parse_mode="HTML")

    message = getattr(event, "_message", None)
    answer = getattr(message, "answer", None)
    if callable(answer):
        return await answer(text, reply_markup=keyboard, parse_mode="HTML")

    reply = getattr(event, "reply", None)
    if callable(reply):
        return await reply(text, buttons=keyboard, parse_mode="html")
    raise TypeError("Could not send the clone membership report")


async def _edit_new_message(message, text, keyboard):
    edit_text = getattr(message, "edit_text", None)
    if callable(edit_text):
        return await edit_text(
            text, reply_markup=keyboard, parse_mode="HTML"
        )

    edit = getattr(message, "edit", None)
    if callable(edit):
        return await edit(text, buttons=keyboard, parse_mode="html")
    raise TypeError("Could not update the clone membership report")


async def _edit_pending_message(message, pending, text, keyboard):
    target = pending.get("target") or {}
    if target.get("chat_id") and target.get("message_id"):
        await message.bot.edit_message_text(
            chat_id=target["chat_id"],
            message_id=target["message_id"],
            text=text,
            reply_markup=keyboard,
            parse_mode="HTML",
        )
        return
    await message.answer(text, reply_markup=keyboard, parse_mode="HTML")


def _parse_selection(raw, available_numbers):
    normalized = (raw or "").replace(",", " ").replace("'", " ").replace(".", " ")
    available_numbers = set(available_numbers)
    selected = set()
    for token in normalized.split():
        if "-" in token:
            start, end = token.split("-", 1)
            if not start.isdigit() or not end.isdigit():
                raise ValueError("Use numbers and ranges such as 1-5 10 17.")
            selected.update(range(min(int(start), int(end)), max(int(start), int(end)) + 1))
        elif token.isdigit():
            selected.add(int(token))
        else:
            raise ValueError("Use numbers and ranges such as 1-5 10 17.")
    if not selected:
        raise ValueError("Enter at least one active clone number.")
    unavailable = sorted(selected - available_numbers)
    if unavailable:
        values = ", ".join(map(str, unavailable))
        raise ValueError(f"Clone number(s) are not active: {values}.")
    return sorted(selected)


async def _join_one(client, item, clone_index=None, retry_callback=None):
    link = item.get("join_link")
    if not link:
        return "skipped"
    invite_hash = _invite_hash(link)
    try:
        if invite_hash:
            await _run_membership_request(
                lambda: client(ImportChatInviteRequest(invite_hash)),
                retry_callback,
            )
        else:
            username = link.rstrip("/").rsplit("/", 1)[-1].split("?", 1)[0]
            entity = await _run_membership_request(
                lambda: client.get_entity(username), retry_callback
            )
            await _run_membership_request(
                lambda: client(JoinChannelRequest(entity)), retry_callback
            )
        return "success"
    except UserAlreadyParticipantError:
        return "already"
    except FloodWaitError as exc:
        await asyncio.sleep(exc.seconds + 1)
        return await _join_one(client, item, clone_index, retry_callback)
    except Exception as exc:
        error_type = type(exc).__name__
        logger.warning(
            "[MEMBERSHIP-JOIN] Clone%s failed: %s",
            clone_index,
            error_type,
        )
        return "failed:" + error_type


async def _leave_one(
    client, item, entity=None, clone_index=None, floodwait_clones=None,
    retry_callback=None,
):
    for attempt in range(2):
        try:
            if entity is None:
                entity = await _run_membership_request(
                    lambda: client.get_entity(_chat_id(item["entity"])),
                    retry_callback,
                )
            if isinstance(entity, Channel):
                await _run_membership_request(
                    lambda: client(LeaveChannelRequest(entity)), retry_callback
                )
                return "success"
            if isinstance(entity, Chat):
                me = await _run_membership_request(client.get_me, retry_callback)
                await _run_membership_request(
                    lambda: client(DeleteChatUserRequest(chat_id=entity.id, user_id=me.id)),
                    retry_callback,
                )
                return "success"
            return "failed"
        except UserNotParticipantError:
            return "already"
        except FloodWaitError as exc:
            if floodwait_clones is not None and clone_index is not None:
                floodwait_clones.add(clone_index)
            if attempt:
                logger.warning(
                    "[MEMBERSHIP-LEAVE] Clone%s failed: FloodWaitError",
                    clone_index,
                )
                return "failed:FloodWaitError"
            await asyncio.sleep(exc.seconds + 1)
        except Exception as exc:
            error_type = type(exc).__name__
            logger.warning(
                "[MEMBERSHIP-LEAVE] Clone%s failed: %s",
                clone_index,
                error_type,
            )
            return "failed:" + error_type
    return "failed:UnknownError"


async def _run_membership_action(
    message, pending, automation, action, indices, owner_id=None,
):
    if owner_id is None:
        owner_id = getattr(getattr(message, "from_user", None), "id", None)
    items = _reports.get(owner_id, [])
    item_index = pending["data"]["item_index"]
    if item_index >= len(items):
        await message.answer("The selected group is no longer available.")
        return
    item = items[item_index]
    if action == "left" and _is_invalid_membership_entity(item["entity"]):
        await message.answer("This entry is not an active group or channel.")
        return
    if action == "left" and _is_bridge_entity(item["entity"]):
        await message.answer("The configured bridge group is protected from leaving.")
        return
    clone_records = {
        number: (client, name)
        for number, client, name in _clone_records(automation)
    }
    current_members = set(item["clones"])
    already_indices = set()
    if action == "left":
        indices = [index for index in indices if index in current_members]
    elif action == "join":
        already_indices = set(indices) & current_members
        indices = [index for index in indices if index not in current_members]
    total = len(indices)
    results = {"success": 0, "already": 0, "failed": 0, "skipped": 0}
    results["already"] = len(already_indices)
    failure_types = set()
    floodwait_clones = set()
    for completed, clone_index in enumerate(indices, start=1):
        if clone_index not in clone_records:
            results["failed"] += 1
            failure_types.add("CloneNotActive")
            continue
        client, name = clone_records[clone_index]
        status = "Joining" if action == "join" else "Leaving"
        percent = int(completed * 100 / total)
        await _edit_pending_message(
            message,
            pending,
            f"{status} {name}...\n{build_progress_bar(percent, 100)}",
            None,
        )
        try:
            result = (
                await _join_one(client, item, clone_index)
                if action == "join"
                else await _leave_one(
                    client,
                    item,
                    item.get("clone_entities", {}).get(clone_index),
                    clone_index,
                    floodwait_clones,
                )
            )
            if result.startswith("failed:"):
                results["failed"] += 1
                failure_types.add(result.partition(":")[2])
            else:
                results[result] += 1
                if action == "join" and result == "already":
                    already_indices.add(clone_index)
        except Exception as exc:
            results["failed"] += 1
            failure_types.add(type(exc).__name__)
    completion_text = (
        f"{action.title()} completed.\n{build_progress_bar(100, 100)}"
    )
    if action == "join" and already_indices:
        names = [
            clone_records[index][1]
            for index in sorted(already_indices)
            if index in clone_records
        ]
        if names:
            completion_text += "\nAlready members: " + ", ".join(names) + "."
    if floodwait_clones:
        names = [
            clone_records[index][1]
            for index in sorted(floodwait_clones)
            if index in clone_records
        ]
        if names:
            completion_text += (
                "\nFloodWait occurred for clone(s): "
                + ", ".join(names)
                + "."
            )
    if results["failed"]:
        details = ", ".join(sorted(failure_types))
        completion_text += f"\nFailed: {results['failed']} clone(s)."
        if details:
            completion_text += " (" + details + ")"
    await _edit_pending_message(message, pending, completion_text, None)
    checking_message = await _answer_new_message(
        message, "Checking clone memberships...", None
    )
    fresh_items = await scan_memberships(automation)
    _reports[owner_id] = fresh_items
    text, keyboard = render_report(
        fresh_items, 1, len(automation.clone_clients), owner_id
    )
    await _edit_new_message(checking_message, text, keyboard)


async def _run_selected_actions(event, automation, user_id, page):
    selections = dict(_selected_actions.get(user_id, {}))
    items = _reports.get(user_id, [])
    clone_records = {
        number: (client, name)
        for number, client, name in _clone_records(automation)
    }
    active_numbers = sorted(clone_records)
    operations = []
    summary = {"joined": 0, "left": 0, "already": 0, "failed": 0}

    for item_index, action in sorted(selections.items()):
        if not 0 <= item_index < len(items):
            summary["failed"] += 1
            continue
        item = items[item_index]
        current_members = set(item.get("clones", []))
        if action == "join":
            already = current_members.intersection(active_numbers)
            targets = [number for number in active_numbers if number not in current_members]
            summary["already"] += len(already)
        else:
            targets = sorted(current_members)
        operations.append((item, action, targets))

    total_work = sum(len(targets) for _, _, targets in operations)
    completed = 0
    for operation_index, (item, action, targets) in enumerate(operations, start=1):
        title = str(item.get("title", "Unknown group"))
        if action == "left" and _is_bridge_entity(item["entity"]):
            summary["failed"] += max(1, len(targets))
            completed += len(targets)
            continue
        if not targets:
            continue
        for clone_index in targets:
            record = clone_records.get(clone_index)
            if record is None:
                summary["failed"] += 1
                completed += 1
                continue
            client, name = record
            status = "Joining" if action == "join" else "Leaving"
            percent = int(completed * 100 / max(1, total_work))
            await _edit_callback(
                event,
                f"Applying selected actions…\n"
                f"Action {operation_index}/{len(operations)}: "
                f"{action.title()} {html.escape(title)}\n"
                f"{status}: {html.escape(str(name))}\n"
                f"{build_progress_bar(percent, 100)}  {completed}/{total_work} clones",
                None,
            )
            async def _show_network_wait():
                await _edit_callback(
                    event,
                    "Applying selected actions…\n"
                    f"Action {operation_index}/{len(operations)}: "
                    f"{action.title()} {html.escape(title)}\n"
                    f"{status}: {html.escape(str(name))}\n"
                    "Waiting for Telegram connection…",
                    None,
                )
            try:
                if action == "join":
                    result = await _join_one(
                        client, item, clone_index, _show_network_wait
                    )
                else:
                    result = await _leave_one(
                        client,
                        item,
                        item.get("clone_entities", {}).get(clone_index),
                        clone_index,
                        retry_callback=_show_network_wait,
                    )
                if result == "success":
                    summary["joined" if action == "join" else "left"] += 1
                elif result == "already":
                    summary["already"] += 1
                elif result == "skipped":
                    summary["failed"] += 1
                else:
                    summary["failed"] += 1
            except Exception as exc:
                summary["failed"] += 1
                logger.warning(
                    "[MEMBERSHIP] %s failed for %s: %s",
                    action,
                    name,
                    type(exc).__name__,
                    exc_info=True,
                )
            completed += 1

    summary_text = (
        "Selected actions completed.\n"
        f"Joined: {summary['joined']} | Left: {summary['left']} | "
        f"Already in desired state: {summary['already']} | "
        f"Failed: {summary['failed']}"
    )
    try:
        refreshed_items = await _scan_with_progress(event, automation)
    except Exception as exc:
        logger.error("[MEMBERSHIP] Refresh after selected actions failed", exc_info=True)
        await _edit_callback(
            event,
            summary_text + f"\n\nRefresh failed: {type(exc).__name__}",
            None,
        )
        return

    _reports[user_id] = refreshed_items
    total_pages = max(1, (len(refreshed_items) + PAGE_SIZE - 1) // PAGE_SIZE)
    page = max(1, min(page, total_pages))
    report_text, keyboard = render_report(
        refreshed_items,
        page,
        len(automation.clone_clients),
        user_id,
    )
    _selected_actions.pop(user_id, None)
    _selection_pages.pop(user_id, None)
    await _edit_callback(event, summary_text + "\n\n" + report_text, keyboard)


async def handle_all_callback(event, data, automation, set_pending_input, clear_pending_input):
    user_id = event.sender_id
    total = len(getattr(automation, "clone_clients", []))
    if data == "menu:all":
        await event.answer()
        items = await _scan_with_progress(event, automation)
        _reports[user_id] = items
        text, keyboard = render_report(items, 1, total, user_id)
        await _edit_callback(event, text, keyboard)
        return
    if data.startswith("all:page:"):
        page = int(data.rsplit(":", 1)[1])
        _selection_pages[user_id] = page
        items = _reports.get(user_id, [])
        text, keyboard = render_report(items, page, total, user_id)
        await _edit_callback(event, text, keyboard)
        await event.answer()
        return
    if data == "all:action:open":
        selections = _selected_actions.get(user_id, {})
        if not selections:
            await event.answer("Select at least one Join or Left action first.", alert=True)
            return
        page = _selection_pages.get(user_id, 1)
        await _edit_callback(
            event,
            f"Are you sure you want to perform the {len(selections)} selected action(s)?",
            _action_confirmation_keyboard(page),
        )
        await event.answer()
        return
    action_confirmation = re.fullmatch(r"all:action:(yes|no):(\d+)", data)
    if action_confirmation:
        action, page = action_confirmation.group(1), int(action_confirmation.group(2))
        if action == "no":
            items = _reports.get(user_id, [])
            text, keyboard = render_report(items, page, total, user_id)
            await _edit_callback(event, text, keyboard)
            await event.answer("No actions performed. Your selections are kept.")
            return
        if user_id in _running_actions:
            await event.answer("Selected actions are already running.", alert=True)
            return
        if not has_selected_membership_actions(user_id):
            await event.answer("No selected actions remain.", alert=True)
            return
        _running_actions.add(user_id)
        await event.answer()
        try:
            await _run_selected_actions(event, automation, user_id, page)
        finally:
            _running_actions.discard(user_id)
        return
    if data == "all:main:no":
        page = _selection_pages.get(user_id, 1)
        items = _reports.get(user_id, [])
        text, keyboard = render_report(items, page, total, user_id)
        await _edit_callback(event, text, keyboard)
        await event.answer("Selections are kept.")
        return
    if data == "all:main:yes":
        _selected_actions.pop(user_id, None)
        _selection_pages.pop(user_id, None)
        from ..menus.main_menu import build_main_menu
        text, keyboard = build_main_menu(automation, user_id=user_id)
        await _edit_callback(event, text, keyboard)
        await event.answer()
        return
    if data in {"all:join_all", "all:left_all"}:
        pending = __import__(
            "clone_settings.callback_handler", fromlist=["get_pending_input"]
        ).get_pending_input(user_id)
        if not pending:
            await event.answer("This action has expired.", alert=True)
            return
        action = "join" if data == "all:join_all" else "left"
        await event.answer()
        await _run_membership_action(
            event._query.message, pending, automation, action,
            sorted(number for number, _, _ in _clone_records(automation)),
            owner_id=user_id,
        )
        clear_pending_input(user_id)
        return
    if data == "all:cancel":
        pending = __import__(
            "clone_settings.callback_handler", fromlist=["get_pending_input"]
        ).get_pending_input(user_id)
        clear_pending_input(user_id)
        items = _reports.get(user_id, [])
        page = pending.get("data", {}).get("page", 1) if pending else 1
        text, keyboard = render_report(items, page, total, user_id)
        await _edit_callback(event, text, keyboard)
        await event.answer()
        return
    match = re.fullmatch(r"all:(join|left):(\d+):(\d+)", data)
    if match:
        action, page, item_index = match.group(1), int(match.group(2)), int(match.group(3))
        items = _reports.get(user_id, [])
        if item_index >= len(items):
            await event.answer("The selected group is no longer available.", alert=True)
            return
        item = items[item_index]
        if action == "join" and not item.get("join_link"):
            await event.answer("No join link was found.", alert=True)
            return
        selections = _selected_for(user_id)
        if selections.get(item_index) == action:
            selections.pop(item_index, None)
            result_text = "Selection cleared."
        else:
            selections[item_index] = action
            result_text = f"{action.title()} action selected."
        if not selections:
            _selected_actions.pop(user_id, None)
        _selection_pages[user_id] = page
        text, keyboard = render_report(items, page, total, user_id)
        await _edit_callback(event, text, keyboard)
        await event.answer(result_text)
        return
    await event.answer("Unknown membership action", alert=True)


async def complete_membership_selection(message, pending, text, automation):
    action = pending["type"].split(":", 2)[1].replace("_selection", "")
    total = len(getattr(automation, "clone_clients", []))
    try:
        available_numbers = {
            number for number, _, _ in _clone_records(automation)
        }
        indices = _parse_selection(text, available_numbers)
    except ValueError as exc:
        await message.answer(f"⚠️ {exc}")
        return
    await _run_membership_action(
        message,
        pending,
        automation,
        action,
        indices,
        owner_id=pending.get("_owner_id"),
    )
