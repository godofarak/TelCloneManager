"""Shell restart command for the Main account's Saved Messages."""

__TCM_FILE_HASH__ = "handlers__shell_handler00001"

import asyncio
import json
import os
import subprocess
from pathlib import Path

from telethon import events


ROOT = Path(__file__).resolve().parents[1]
NOTICE_FILE = ROOT / "shell_restart_notice.json"


def _write_notice(chat_id, message_id):
    temporary = NOTICE_FILE.with_suffix(".tmp")
    temporary.write_text(
        json.dumps(
            {"chat_id": int(chat_id), "message_id": int(message_id)},
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )
    os.replace(temporary, NOTICE_FILE)


def register_shell_handler(automation):
    admin_id = automation._admin_user_id

    @automation.main_client.on(
        events.NewMessage(
            pattern=r'^Shell\s+"restart"\s*$',
            from_users=admin_id,
        )
    )
    async def _shell_restart(event):
        if event.chat_id != admin_id:
            return
        _write_notice(event.chat_id, event.id)
        try:
            await event.edit("Restarting...", parse_mode=None)
        except Exception:
            pass
        await asyncio.sleep(0.25)
        subprocess.Popen(
            ["bash", str(ROOT / "shell.sh"), "restart"],
            cwd=str(ROOT),
            start_new_session=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

