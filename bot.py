

"""
Telegram bot runner — direct execution with state persistence.
Runs the Telegram bot with Telethon + starts:
  - Internal admin API (localhost:1600)
  - Clone Manager bot — inline settings bot via BotFather

Features:
  - Persistent state (loops/sequential sends/hunt-clicks resume after restart)
  - Invalid sessions remain available for inspection
  - Hot reload support
  - Temporary Main delegation
  - Graceful shutdown
"""

__TCM_FILE_HASH__ = "bot00003"

import os
import sys

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE_DIR)

from first_run_setup import (
    ensure_dotenv,
)

ensure_dotenv()

from progress_bar import configure_progress_bar

PROGRESS_BAR = {"filled": "▰", "empty": "▱", "width": 10}
configure_progress_bar(PROGRESS_BAR)






def _load_dotenv():
    """Load .env file into os.environ (no external dependency)."""
    env_path = os.path.join(BASE_DIR, ".env")
    if not os.path.isfile(env_path):
        return
    with open(env_path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if "=" not in line:
                continue
            key, _, value = line.partition("=")
            key = key.strip()
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
                value = value[1:-1]
            os.environ.setdefault(key, value)


_load_dotenv()


from first_run_setup import run_first_run_setup

if __name__ == "__main__":
    run_first_run_setup()


import asyncio
import logging
import glob
import re
import time
import subprocess
import threading
from typing import List, Optional

from telethon import TelegramClient
from telethon.errors import (
    AuthKeyDuplicatedError,
    AuthKeyUnregisteredError,
    UserDeactivatedError,
    UserDeactivatedBanError,
    SessionRevokedError,
    SessionExpiredError,
    UnauthorizedError,
)

from config import (
    API_ID, API_HASH,
    MAIN_USER_ID,
    SESSIONS_DIR,
    MAIN_SESSION_NAME,
    BRIDGE_GROUP,
    BUTTON_CLICK_TIMEOUT,
    AUTO_DELETE_DELAY,
)
from logger_setup import setup_logging, print_banner, print_status_box
from colors import C
from loop_manager import LoopRegistry
from handlers import register_all_handlers
from admin_api import (
    set_automation as set_api_automation,
    run_admin_api,
)
from temp_main_manager import temp_main

setup_logging()
logger = logging.getLogger("TG-Auto")






DEAD_SESSION_ERRORS = (
    AuthKeyDuplicatedError,
    AuthKeyUnregisteredError,
    UserDeactivatedError,
    UserDeactivatedBanError,
    SessionRevokedError,
    SessionExpiredError,
    UnauthorizedError,
)

TELEGRAM_PROBE_HOST = "api.telegram.org"
TELEGRAM_PROBE_PORT = 443
TELEGRAM_PROBE_TIMEOUT = 3.0
TELEGRAM_RETRY_INTERVAL_SECONDS = 60


async def _telegram_latency_ms():
    """Return TCP connect latency to Telegram, or None when unavailable."""
    writer = None
    started = time.monotonic()
    try:

        _, writer = await asyncio.wait_for(
            asyncio.open_connection(TELEGRAM_PROBE_HOST, TELEGRAM_PROBE_PORT),
            timeout=TELEGRAM_PROBE_TIMEOUT,
        )
        latency_ms = (time.monotonic() - started) * 1000
        return latency_ms
    except (OSError, asyncio.TimeoutError):
        return None
    finally:
        if writer is not None:
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass


async def _send_saved_messages_probe(client):
    """Verify that the authorized account can perform an authenticated RPC."""
    message = await client.send_message(
        "me", f"TelCloneManager session check {os.urandom(6).hex()}"
    )
    try:
        await client.delete_messages("me", [message.id])
    except Exception:
        logger.debug("Could not remove the Saved Messages health-check message")


def _is_transient_telegram_error(exc):
    """Recognize transport/server failures that must not invalidate a session."""
    if isinstance(exc, (OSError, ConnectionError, asyncio.TimeoutError)):
        return True
    error_name = type(exc).__name__.lower()
    return any(
        marker in error_name
        for marker in (
            "timeout", "connection", "server", "rpccallfail", "interdc",
        )
    )


async def _notify_failed_clone(automation, clone_name, reason):
    """Queue a clone health alert for delivery through the manager bot."""
    await automation.notify_clone_session_issue(clone_name, reason)






def validate_config():
    if BRIDGE_GROUP is not None:
        if not isinstance(BRIDGE_GROUP, int):
            raise TypeError("BRIDGE_GROUP must be int or None")
        if BRIDGE_GROUP >= 0:
            raise ValueError("BRIDGE_GROUP must be negative")
        logger.info(f"[CONFIG] BRIDGE_GROUP={BRIDGE_GROUP} ✓")
    else:
        logger.info("[CONFIG] BRIDGE_GROUP=None")

    if not isinstance(BUTTON_CLICK_TIMEOUT, int) or BUTTON_CLICK_TIMEOUT < 1:
        raise ValueError("BUTTON_CLICK_TIMEOUT must be positive int")
    logger.info(f"[CONFIG] BUTTON_CLICK_TIMEOUT={BUTTON_CLICK_TIMEOUT}s ✓")
    logger.info(f"[CONFIG] AUTO_DELETE_DELAY={AUTO_DELETE_DELAY}s ✓")






def safe_discover_sessions():
    """Discover sessions safely — never raises."""
    from commander_manager import active_name, is_commander_name

    if not os.path.isdir(SESSIONS_DIR):
        os.makedirs(SESSIONS_DIR, exist_ok=True)
        logger.warning("[DISCOVERY] Created empty sessions directory")
        return None, []

    files = glob.glob(os.path.join(SESSIONS_DIR, "*.session"))
    if not files:
        logger.warning("[DISCOVERY] No .session files found")
        return None, []

    main_path = None
    clone_paths = []
    active_commander = active_name()

    for sf in files:
        base = os.path.splitext(os.path.basename(sf))[0]
        if base.startswith("_"):
            continue
        path = os.path.join(SESSIONS_DIR, base)
        if is_commander_name(base):
            if base.lower() == (active_commander or "").lower():
                main_path = path
            continue
        if base.lower() == MAIN_SESSION_NAME.lower():
            main_path = path
        else:
            clone_paths.append(path)

    def _key(p):
        parts = re.split(r'(\d+)', os.path.basename(p))
        return [int(x) if x.isdigit() else x.lower() for x in parts]

    clone_paths.sort(key=_key)

    if main_path is None:
        logger.warning(
            f"[DISCOVERY] Main session ({MAIN_SESSION_NAME}.session) not found"
        )
    else:
        logger.info(f"[DISCOVERY] Main → {os.path.basename(main_path)}")

    for i, cp in enumerate(clone_paths):
        logger.info(f"[DISCOVERY] Clone #{i + 1} → {os.path.basename(cp)}")

    logger.info(
        f"[DISCOVERY] Found {'1' if main_path else '0'} Main + "
        f"{len(clone_paths)} Clone(s)"
    )
    return main_path, clone_paths






class TelegramAutomation:

    def __init__(self):
        self.main_client = None
        self.commander_clients = {}
        self.clone_clients = []
        self.clone_names = []
        self._admin_user_id = None
        self.mirror_mode = False
        try:
            from clone_settings.normal_mode_store import (
                load_normal_mode_enabled,
            )
            self.normal_mode = load_normal_mode_enabled()
        except Exception:
            self.normal_mode = False
        self.loops = LoopRegistry()


        self.bot_running = False
        self.startup_error = None
        self.main_available = False


        self._reload_requested = False
        self._reload_lock = asyncio.Lock()
        self._reload_flag_lock = threading.Lock()
        self._event_loop = None
        self._repairing = False
        self._repair_main_task = None
        self._main_recovery_task = None
        self._main_recovery_monitor_task = None
        self._main_recovery_lock = asyncio.Lock()
        self._source_restart_requested = False
        self._telethon_state_lock = asyncio.Lock()
        self._telethon_task = None
        self._telethon_state = "stopped"


        self._shutdown_requested = False
        self._shutdown_event = asyncio.Event()
        self._shutdown_started = False
        self._shutdown_complete_event = asyncio.Event()
        self._terminal_controls = None


        self._temp_main_active = False
        self._temp_main_user_id = None
        self._session_health_alerted = set()
        self._pending_session_health_alerts = {}
        self._session_health_monitor_task = None
        self._clone_preflight_complete = False

    async def notify_clone_session_issue(self, clone_name, reason):
        """Notify the administrator through the bot token, once per clone."""
        name = os.path.splitext(os.path.basename(str(clone_name)))[0]
        if not name:
            return
        if name in self._session_health_alerted:
            return
        self._session_health_alerted.add(name)
        self._pending_session_health_alerts[name] = str(reason)
        await self.flush_pending_session_health_alerts()

    async def flush_pending_session_health_alerts(self):
        if not self._pending_session_health_alerts:
            return
        try:
            from clone_settings.bot_core import get_bot_client, get_admin_user_id
            from clone_settings.utils.keyboards import make_inline_keyboard

            bot = get_bot_client()
            admin_id = get_admin_user_id() or MAIN_USER_ID
            if bot is None or admin_id is None:
                return
            for name, reason in list(self._pending_session_health_alerts.items()):
                keyboard = make_inline_keyboard([
                    [("Recreate session", f"session:health:recreate:{name}")],
                    [("Delete and repair sessions", f"session:health:repair:{name}")],
                ])
                await bot.send_message(
                    int(admin_id),
                    f"Clone session {name} is unauthorized or unhealthy.\n"
                    f"Status: {reason}\n\n"
                    "Choose an option to recreate this session or repair sessions.",
                    reply_markup=keyboard,
                )
                self._pending_session_health_alerts.pop(name, None)
        except Exception:
            logger.warning(
                "[SESSION] Could not deliver clone health alert through bot; "
                "it remains queued",
                exc_info=True,
            )

    async def _monitor_clone_sessions(self):
        """Revalidate each active clone periodically and alert on failures."""
        while not self._shutdown_requested:
            try:
                await asyncio.sleep(300)
                for name, client in list(zip(self.clone_names, self.clone_clients)):
                    session_key = os.path.splitext(os.path.basename(name))[0]
                    try:
                        if not client.is_connected():
                            await client.connect()
                        if not await client.is_user_authorized():
                            raise UnauthorizedError("session is not authorized")
                        user = await client.get_me()
                        await _send_saved_messages_probe(client)
                        from session_manager import get_session_info, save_session_info
                        info = get_session_info(session_key)
                        expected_id = info.get("user_id")
                        if expected_id is not None and int(expected_id) != int(user.id):
                            raise RuntimeError(
                                f"account ID mismatch (saved {expected_id}, got {user.id})"
                            )
                        save_session_info(
                            session_key,
                            info.get("phone") or getattr(user, "phone", "") or "",
                            "clone",
                            user_id=user.id,
                        )
                        if session_key in self._session_health_alerted:
                            self._session_health_alerted.discard(session_key)
                            self._pending_session_health_alerts.pop(
                                session_key, None
                            )
                            logger.info(
                                "[SESSION-HEALTH] %s recovered; alert cleared",
                                session_key,
                            )
                        logger.debug(
                            "[SESSION-HEALTH] %s reachable (user ID %s)",
                            name,
                            user.id,
                        )
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        logger.warning(
                            "[SESSION-HEALTH] %s check failed: %s: %s",
                            name,
                            type(exc).__name__,
                            exc,
                        )


                        if (
                            not _is_transient_telegram_error(exc)
                            and await _telegram_latency_ms() is not None
                        ):
                            await self.notify_clone_session_issue(
                                name, f"{type(exc).__name__}: {exc}"
                            )
                await self.flush_pending_session_health_alerts()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("[SESSION-HEALTH] Monitor iteration failed")





    def is_admin(self, event):
        if temp_main.active:
            if event.sender_id == temp_main.temp_user_id:
                return True
            if event.sender_id == self._admin_user_id:
                raw = (event.raw_text or "").strip().lower()
                if raw.startswith("untmp main") or raw.startswith("temp main"):
                    return True
                return False
            return False

        return (
            self._admin_user_id is not None
            and event.sender_id == self._admin_user_id
        )





    def _set_reload_requested(self) -> bool:
        with self._reload_flag_lock:
            if self._reload_requested:
                return False
            self._reload_requested = True
            return True

    def _clear_reload_requested(self):
        with self._reload_flag_lock:
            self._reload_requested = False

    def request_reload(self):
        if not self._set_reload_requested():
            return {"success": False, "message": "Reload already in progress"}
        logger.info("[RELOAD] Reload requested")
        return {"success": True, "message": "Reload triggered. Wait 5-10s."}

    def request_main_recovery(self):
        """Attach a newly created Main session without reloading clones or loops."""
        loop = self._event_loop
        if loop is None or loop.is_closed():
            return {"success": False, "message": "Application loop unavailable"}
        loop.call_soon_threadsafe(self._schedule_main_recovery)
        return {"success": True, "message": "Main reconnect scheduled"}

    def _schedule_main_recovery(self):
        if (
            self._main_recovery_task is not None
            and not self._main_recovery_task.done()
        ):
            return
        self._main_recovery_task = asyncio.create_task(
            self._recover_main_session(),
            name="main-session-recovery",
        )

    async def _recover_main_session(self, notify_failure=True):
        async with self._main_recovery_lock:
            client = None
            try:
                existing = self.main_client
                if existing is not None and existing.is_connected():
                    try:
                        await existing.get_me()
                        self.main_available = True
                        self.bot_running = True
                        return True
                    except Exception:
                        await self._safe_disconnect_main()

                main_path, _ = safe_discover_sessions()
                if main_path is None:
                    from commander_manager import active_name, path_for
                    active = active_name()
                    candidate = path_for(active) if active else None
                    if candidate is not None and os.path.isfile(candidate):
                        main_path = str(candidate)
                        if main_path.endswith(".session"):
                            main_path = main_path[:-len(".session")]
                if main_path is None:
                    raise FileNotFoundError("Main session file was not found")

                client = TelegramClient(main_path, API_ID, API_HASH)
                await client.connect()
                if not await client.is_user_authorized():
                    raise RuntimeError("Main session is not authorized")
                me = await client.get_me()

                self.main_client = client
                self.main_available = True
                await self._resolve_admin_id()
                from commander_manager import active_name, register_identity
                register_identity(active_name() or MAIN_SESSION_NAME, me.id)
                register_all_handlers(self)
                self.bot_running = True

                if (
                    self._repair_main_task is None
                    or self._repair_main_task.done()
                ):
                    self._repair_main_task = asyncio.create_task(
                        self._run_main_forever(),
                        name="main-session-runner",
                    )
                logger.info(
                    "[MAIN] Reconnected session for %s (ID=%s); clone loops remain active",
                    me.first_name,
                    me.id,
                )
                await self._notify_main_recovery(
                    "✅ Main account is connected and ready.",
                    delete_after=5,
                )
                return True
            except Exception as exc:
                if client is not None:
                    try:
                        await client.disconnect()
                    except Exception:
                        pass
                if self.main_client is client:
                    self.main_client = None
                self.main_available = False
                self.bot_running = False
                logger.error(
                    "[MAIN] Could not attach the new session: %s",
                    exc,
                    exc_info=True,
                )
                if notify_failure:
                    await self._notify_main_recovery(
                        "❌ Main session was created, but could not connect. "
                        "The bot is still running; you can retry session setup."
                    )
                return False

    async def _monitor_main_recovery(self, interval=60):
        """Retry attaching the existing Main session while bootstrap mode is active."""
        while not self._shutdown_requested and not self.main_available:
            try:
                latency_ms = await _telegram_latency_ms()
                if latency_ms is None:
                    logger.warning(
                        "[MAIN] Telegram is unreachable; retrying Main session in %ss",
                        interval,
                    )
                else:
                    logger.info(
                        "[MAIN] Retrying existing Main session attachment"
                    )
                    if await self._recover_main_session(notify_failure=False):
                        logger.info("[MAIN] Automatic session recovery succeeded")
                        return
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(
                    "[MAIN] Automatic session retry failed: %s: %s",
                    type(exc).__name__,
                    exc,
                )
            await asyncio.sleep(interval)

    async def _notify_main_recovery(self, text, delete_after=None):
        try:
            from clone_settings.bot_core import get_bot_client
            bot = get_bot_client()
            recipient = MAIN_USER_ID or self._admin_user_id
            if bot is not None and recipient is not None:
                sent = await bot.send_message(int(recipient), text)
                if delete_after is not None:
                    await asyncio.sleep(delete_after)
                    try:
                        await bot.delete_message(
                            chat_id=int(recipient),
                            message_id=sent.message_id,
                        )
                    except Exception:
                        logger.debug(
                            "[MAIN] Could not delete recovery notice",
                            exc_info=True,
                        )
        except Exception:
            logger.debug("[MAIN] Could not send recovery status", exc_info=True)

    def request_shutdown(self):
        if self._shutdown_requested:
            return {"success": False, "message": "Shutdown already in progress"}
        self._shutdown_requested = True
        logger.info("[SHUTDOWN] Update shutdown requested")
        if self._event_loop is not None:
            self._event_loop.call_soon_threadsafe(self._begin_shutdown)
        return {"success": True, "message": "Shutdown requested"}

    def _begin_shutdown(self):
        """Wake the main run loop and start the one shutdown operation."""
        self._shutdown_event.set()
        asyncio.create_task(self.shutdown())

    def telethon_status(self):
        connected = bool(
            self.main_client is not None
            and self.main_client.is_connected()
        )
        return {
            "success": True,
            "service": "telethon",
            "state": "running" if connected else self._telethon_state,
            "main_online": connected,
            "clones_online": sum(
                1 for client in self.clone_clients
                if client.is_connected()
            ),
            "clones_total": len(self.clone_clients),
        }

    def start_telethon_sync(self, timeout=180):
        if self._event_loop is None or self._event_loop.is_closed():
            return {"success": False, "message": "Event loop unavailable"}
        future = asyncio.run_coroutine_threadsafe(
            self._start_telethon(),
            self._event_loop,
        )
        try:
            return future.result(timeout=timeout)
        except Exception as exc:
            future.cancel()
            return {"success": False, "message": str(exc)}

    def stop_telethon_sync(self, timeout=180):
        if self._event_loop is None or self._event_loop.is_closed():
            return {"success": False, "message": "Event loop unavailable"}
        future = asyncio.run_coroutine_threadsafe(
            self._stop_telethon(),
            self._event_loop,
        )
        try:
            return future.result(timeout=timeout)
        except Exception as exc:
            future.cancel()
            return {"success": False, "message": str(exc)}

    def restart_telethon_sync(self, timeout=300):
        if self._event_loop is None or self._event_loop.is_closed():
            return {"success": False, "message": "Event loop unavailable"}
        future = asyncio.run_coroutine_threadsafe(
            self._restart_telethon(),
            self._event_loop,
        )
        try:
            return future.result(timeout=timeout)
        except Exception as exc:
            future.cancel()
            return {"success": False, "message": str(exc)}

    async def _stop_telethon(self):
        async with self._telethon_state_lock:
            if self._telethon_state == "stopping":
                return {"success": False, "message": "Telethon stop already running"}
            self._telethon_state = "stopping"
            try:
                await self.loops.cancel_all()
            except Exception:
                pass
            for client in list(self.clone_clients):
                try:
                    await client.disconnect()
                except Exception:
                    pass
            if self.main_client is not None:
                try:
                    await self.main_client.disconnect()
                except Exception:
                    pass
            for client in self.commander_clients.values():
                try:
                    await client.disconnect()
                except Exception:
                    pass
            self.commander_clients = {}
            self.main_client = None
            self.clone_clients = []
            self.clone_names = []
            self._admin_user_id = None
            self.main_available = False
            self.bot_running = False
            self._telethon_state = "stopped"
            return {"success": True, "message": "Telethon stopped"}

    async def _start_telethon(self):
        async with self._telethon_state_lock:
            if (
                self.main_client is not None
                and self.main_client.is_connected()
            ):
                self._telethon_state = "running"
                return self.telethon_status()
            self._telethon_state = "starting"
            self.clone_clients = []
            self.clone_names = []
            success = await self.initialize()
            if not success or self.main_client is None:
                self._telethon_state = "failed"
                return {
                    "success": False,
                    "message": self.startup_error or "Telethon start failed",
                }
            register_all_handlers(self)
            self.bot_running = True
            self._telethon_state = "running"
            if (
                self._telethon_task is None
                or self._telethon_task.done()
            ):
                self._telethon_task = asyncio.create_task(
                    self._run_main_forever()
                )
            return {
                "success": True,
                "message": "Telethon started",
                **self.telethon_status(),
            }

    async def _restart_telethon(self):
        await self._stop_telethon()
        await asyncio.sleep(1)
        return await self._start_telethon()

    def repair_sessions_sync(self, timeout=300):
        """Run session repair on the bot's own asyncio loop."""
        if self._event_loop is None or self._event_loop.is_closed():
            return {
                "success": False,
                "message": "Bot event loop is not available",
            }
        future = asyncio.run_coroutine_threadsafe(
            self._repair_sessions(),
            self._event_loop,
        )
        try:
            return future.result(timeout=timeout)
        except TimeoutError:
            future.cancel()
            return {
                "success": False,
                "message": f"Repair timed out after {timeout}s",
            }
        except Exception as exc:
            return {"success": False, "message": str(exc)}

    async def repair_clone_sessions_from_manager(
        self, progress_callback=None, delete_clone_name=None
    ):
        """Repair clone files after closing their active Telethon clients."""
        async with self._reload_lock:
            if self._repairing:
                return {"success": False, "message": "Repair already running"}
            self._repairing = True
            try:
                if self.main_client is not None:
                    try:
                        await self.main_client.disconnect()
                    except Exception as exc:
                        logger.warning(
                            "[REPAIR] Could not disconnect Main client: %s",
                            exc,
                        )
                    self.main_client = None
                for client in list(self.clone_clients):
                    try:
                        await client.disconnect()
                    except Exception as exc:
                        logger.warning(
                            "[REPAIR] Could not disconnect clone client: %s",
                            exc,
                        )
                for client in self.commander_clients.values():
                    try:
                        await client.disconnect()
                    except Exception as exc:
                        logger.warning(
                            "[REPAIR] Could not disconnect commander client: %s",
                            exc,
                        )
                self.commander_clients = {}
                self.clone_clients = []
                self.clone_names = []

                delete_name = delete_clone_name
                if delete_name:
                    from session_manager import delete_session
                    deleted = delete_session(delete_name, "clone")
                    if deleted.get("success"):
                        self._session_health_alerted.discard(delete_name)
                        self._pending_session_health_alerts.pop(delete_name, None)
                    elif "not found" not in deleted.get("message", "").lower():
                        return deleted

                from session_manager import repair_clone_sessions
                report = await repair_clone_sessions(
                    progress_callback=progress_callback
                )
                self.request_reload()
                return report
            finally:
                self._repairing = False

    async def _repair_sessions(self):
        async with self._reload_lock:
            if self._repairing:
                return {"success": False, "message": "Repair already running"}
            self._repairing = True
            self.bot_running = False
            logger.info("[REPAIR] Stopping bot and checking sessions")
            try:
                try:
                    from clone_settings.bot_core import stop_bot
                    await stop_bot()
                except Exception:
                    pass

                try:
                    await self.loops.cancel_all()
                except Exception as exc:
                    logger.warning("[REPAIR] Could not stop loops: %s", exc)

                for client in self.clone_clients:
                    try:
                        await client.disconnect()
                    except Exception:
                        pass
                for client in self.commander_clients.values():
                    try:
                        await client.disconnect()
                    except Exception:
                        pass
                self.commander_clients = {}
                if self.main_client:
                    try:
                        await self.main_client.disconnect()
                    except Exception:
                        pass

                self.main_client = None
                self.clone_clients = []
                self.clone_names = []
                self._admin_user_id = None
                self.mirror_mode = False

                from session_manager import repair_clone_sessions
                report = await repair_clone_sessions()

                success = await self.initialize()
                if not success or self.main_client is None:
                    report["success"] = False
                    report["message"] = "Sessions repaired, but bot restart failed"
                    return report




                if not self.main_client.is_connected():
                    await self.main_client.connect()
                if not self.main_client.is_connected():
                    raise ConnectionError("Main client did not reconnect")

                connected_clones = 0
                for index, client in enumerate(self.clone_clients):
                    if not client.is_connected():
                        await client.connect()
                    if client.is_connected():
                        connected_clones += 1
                    else:
                        logger.warning(
                            "[REPAIR] Clone %s is still disconnected",
                            self.clone_names[index],
                        )

                self.main_available = True
                register_all_handlers(self)
                logger.info(
                    "[REPAIR] Telethon clients online: main + %s/%s clones",
                    connected_clones,
                    len(self.clone_clients),
                )
                asyncio.create_task(self._resume_after_startup())
                self._start_clone_manager()
                self.bot_running = True
                if (
                    self._repair_main_task is None
                    or self._repair_main_task.done()
                ):
                    self._repair_main_task = asyncio.create_task(
                        self._run_main_forever()
                    )
                report["message"] = "Sessions repaired and bot restarted"
                report["online_clones"] = connected_clones
                return report
            finally:
                self._repairing = False

    async def _handle_unexpected_main_disconnect(self, reason: str):
        self.bot_running = False
        if self._repairing:
            logger.info("[MAIN] Disconnected for session repair")
            return
        if self._shutdown_requested:
            logger.info(f"[MAIN] Disconnected during shutdown: {reason}")
            return
        if self._set_reload_requested():
            logger.warning(
                f"[MAIN] Unexpected disconnect — scheduling reload: {reason}"
            )
        else:
            logger.warning(
                f"[MAIN] Unexpected disconnect while reload pending: {reason}"
            )

    async def _do_reload(self):
        async with self._reload_lock:
            logger.info("=" * 60)
            logger.info("[RELOAD] Starting bot reload…")
            logger.info("=" * 60)

            if temp_main.active:
                temp_main.deactivate()
                self._temp_main_active = False
                self._temp_main_user_id = None

            try:
                await self.loops.cancel_all()
            except Exception as e:
                logger.error(f"[RELOAD] Cancel loops failed: {e}")

            for client in self.clone_clients:
                try:
                    await client.disconnect()
                except Exception:
                    pass
            for client in self.commander_clients.values():
                try:
                    await client.disconnect()
                except Exception:
                    pass
            self.commander_clients = {}

            if self.main_client:
                try:
                    await self.main_client.disconnect()
                except Exception:
                    pass

            self.main_client = None
            self.clone_clients = []
            self.clone_names = []
            self._admin_user_id = None
            self.mirror_mode = False
            self.bot_running = False
            self.main_available = False
            self.startup_error = None

            reload_succeeded = False
            try:
                success = await self.initialize()

                if success and self.main_client is not None:
                    try:
                        register_all_handlers(self)
                        logger.info("[RELOAD] ✓ Handlers re-registered")
                        self.bot_running = True
                        reload_succeeded = True

                        asyncio.create_task(self._resume_after_startup())
                        asyncio.create_task(self._run_main_forever())

                        logger.info("=" * 60)
                        logger.info("[RELOAD] ✓ Bot reloaded successfully")
                        logger.info("=" * 60)
                    except Exception as e:
                        logger.error(
                            f"[RELOAD] Handler failed: {e}", exc_info=True,
                        )
                        self.startup_error = str(e)
                else:
                    logger.error("[RELOAD] ✗ Reload failed")
            finally:
                if reload_succeeded:
                    self._clear_reload_requested()

    async def _run_main_forever(self):
        try:
            if self.main_client:
                await self.main_client.run_until_disconnected()
                await self._handle_unexpected_main_disconnect(
                    "run_until_disconnected returned"
                )
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error(f"[MAIN] Disconnected with error: {e}")
            await self._handle_unexpected_main_disconnect(
                f"{type(e).__name__}: {e}"
            )

    async def _reload_watcher(self):
        while True:
            try:
                if self._reload_requested and not self._reload_lock.locked():


                    latency_ms = await _telegram_latency_ms()
                    if latency_ms is None:
                        logger.warning(
                            "[NETWORK] Telegram TCP probe unavailable; "
                            "retrying in 60 seconds"
                        )
                        controls = self._terminal_controls
                        for remaining in range(
                            TELEGRAM_RETRY_INTERVAL_SECONDS, 0, -1
                        ):
                            if self._shutdown_requested:
                                return
                            if controls is not None:
                                controls.set_network_status(
                                    f"Telegram unavailable; retry in {remaining}s"
                                )
                            await asyncio.sleep(1)
                        if controls is not None:
                            controls.set_network_status("")
                        continue
                    if self._terminal_controls is not None:
                        self._terminal_controls.set_network_status("")
                    await self._do_reload()
                await asyncio.sleep(1)
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"[RELOAD-WATCHER] {e}")
                await asyncio.sleep(5)





    async def _preflight_clone_sessions(self, clone_paths):
        """Check every CloneN session even when Main cannot start."""
        if self._clone_preflight_complete:
            return
        from session_manager import get_session_info, save_session_info

        for path in clone_paths:
            name = os.path.splitext(os.path.basename(path))[0]
            if not re.fullmatch(r"Clone\d+", name):
                continue
            client = None
            try:
                client = TelegramClient(path, API_ID, API_HASH)
                await client.connect()
                if not await client.is_user_authorized():
                    raise UnauthorizedError("session is not authorized")
                user = await client.get_me()
                await _send_saved_messages_probe(client)
                info = get_session_info(name)
                expected_id = info.get("user_id")
                if expected_id is not None and int(expected_id) != int(user.id):
                    raise RuntimeError(
                        f"account ID mismatch (saved {expected_id}, got {user.id})"
                    )
                save_session_info(
                    name,
                    info.get("phone") or getattr(user, "phone", "") or "",
                    "clone",
                    user_id=user.id,
                )
                logger.info(
                    "[SESSION-HEALTH] Startup check passed for %s (user ID %s)",
                    name,
                    user.id,
                )
            except Exception as exc:
                logger.warning(
                    "[SESSION-HEALTH] Startup check failed for %s: %s: %s",
                    name,
                    type(exc).__name__,
                    exc,
                )
                if (
                    not _is_transient_telegram_error(exc)
                    and await _telegram_latency_ms() is not None
                ):
                    await self.notify_clone_session_issue(
                        name, f"{type(exc).__name__}: {exc}"
                    )
            finally:
                if client is not None:
                    try:
                        await client.disconnect()
                    except Exception:
                        pass
        self._clone_preflight_complete = True

    async def initialize(self):
        latency_ms = await _telegram_latency_ms()
        if latency_ms is None:
                logger.warning(
                    "[STARTUP] Telegram TCP latency probe unavailable; "
                    "connecting account sessions directly"
                )
        else:
            logger.info("[STARTUP] Telegram TCP latency: %.0f ms", latency_ms)

        try:
            from session_manager import REPAIR_STATE_FILE, repair_clone_sessions
            if os.path.isfile(REPAIR_STATE_FILE):
                logger.warning("[REPAIR] Resuming interrupted Session Repair")
                await repair_clone_sessions()
        except Exception as exc:
            self.startup_error = f"Interrupted session repair failed: {exc}"
            logger.error("[REPAIR] Resume failed: %s", exc, exc_info=True)
            return False

        main_path, clone_paths = safe_discover_sessions()

        if main_path is None:
            await self._preflight_clone_sessions(clone_paths)
            self.startup_error = "No Main session found."
            logger.error(f"[MAIN] ✗ {self.startup_error}")
            return False

        try:
            self.main_client = TelegramClient(main_path, API_ID, API_HASH)
            await self.main_client.connect()

            if not await self.main_client.is_user_authorized():
                await self._safe_disconnect_main()
                fallback_path = os.path.join(SESSIONS_DIR, "Main.session")
                if (
                    os.path.basename(main_path).lower()
                    == "main_commander.session"
                    and os.path.isfile(fallback_path)
                    and os.path.abspath(fallback_path) != os.path.abspath(main_path)
                ):
                    logger.warning(
                        "[MAIN] main_commander.session is not authorized; "
                        "checking legacy Main.session"
                    )
                    self.main_client = TelegramClient(
                        fallback_path,
                        API_ID,
                        API_HASH,
                    )
                    await self.main_client.connect()
                    if await self.main_client.is_user_authorized():
                        main_path = fallback_path
                        clone_paths = [
                            path for path in clone_paths
                            if os.path.abspath(path) != os.path.abspath(fallback_path)
                        ]
                        logger.warning(
                            "[MAIN] Using authorized legacy Main.session "
                            "as the active commander fallback"
                        )
                    else:
                        await self._safe_disconnect_main()
                        await self._preflight_clone_sessions(clone_paths)
                        self.startup_error = (
                            "main_commander.session and legacy Main.session "
                            "are not authorized. Recreate the commander session."
                        )
                        logger.error(f"[MAIN] ✗ {self.startup_error}")
                        return False
                else:
                    await self._preflight_clone_sessions(clone_paths)
                    self.startup_error = (
                        "Main session not authorized. Recreate via CLI."
                    )
                    logger.error(f"[MAIN] ✗ {self.startup_error}")
                    return False

            main_me = await self.main_client.get_me()
            from session_manager import get_session_info, save_session_info
            main_session_name = os.path.splitext(os.path.basename(main_path))[0]
            saved_main_info = get_session_info(main_session_name)
            saved_main_id = saved_main_info.get("user_id")
            if saved_main_id is not None and int(saved_main_id) != int(main_me.id):
                await self._preflight_clone_sessions(clone_paths)
                self.startup_error = (
                    f"Main session identity mismatch for {main_session_name}"
                )
                logger.error("[MAIN] ✗ %s", self.startup_error)
                await self._safe_disconnect_main()
                return False
            save_session_info(
                main_session_name,
                saved_main_info.get("phone") or getattr(main_me, "phone", "") or "",
                "main",
                user_id=main_me.id,
            )
            logger.info(
                f"[MAIN] ✓ Connected: {main_me.first_name} "
                f"(@{main_me.username}, ID={main_me.id})"
            )
            self.main_available = True

        except DEAD_SESSION_ERRORS as e:
            await self._preflight_clone_sessions(clone_paths)
            self.startup_error = (
                f"Main session DEAD ({type(e).__name__})."
            )
            logger.error(f"[MAIN] ✗ {self.startup_error}")
            await self._safe_disconnect_main()
            return False

        except Exception as e:
            await self._preflight_clone_sessions(clone_paths)
            self.startup_error = (
                f"Main connection failed: {type(e).__name__}: {e}"
            )
            logger.error(f"[MAIN] ✗ {self.startup_error}")
            await self._safe_disconnect_main()
            return False

        await self._resolve_admin_id()
        await self._load_commander_identities()


        try:
            from session_manager import (
                auto_join_bridge,
                bridge_join_was_completed,
                get_bridge_invite_link,
            )
            invite_link = get_bridge_invite_link()
            bridge_enabled = invite_link and BRIDGE_GROUP is not None
        except Exception as e:
            logger.error(f"[BRIDGE-JOIN] Setup error: {e}")
            invite_link = None
            bridge_enabled = False

        if bridge_enabled and not bridge_join_was_completed("Main"):
            logger.info("[BRIDGE-JOIN] [Main] Joining bridge…")
            try:
                await auto_join_bridge(self.main_client, "Main")
                await asyncio.sleep(2)
            except Exception as e:
                logger.error(f"[BRIDGE-JOIN] [Main] Failed: {e}")
        elif bridge_enabled:
            logger.debug("[BRIDGE-JOIN] [Main] Already processed for this invite")


        for cp in clone_paths:
            name = os.path.basename(cp)
            client = None
            try:
                client = TelegramClient(cp, API_ID, API_HASH)
                await client.connect()

                if not await client.is_user_authorized():
                    logger.warning(f"[CLONE] ✗ {name}: not authorized")
                    try:
                        await client.disconnect()
                    except Exception:
                        pass
                    if await _telegram_latency_ms() is not None:
                        await _notify_failed_clone(
                            self, name, "Telegram session is not authorized"
                        )
                    continue

                me = await client.get_me()
                await _send_saved_messages_probe(client)
                from session_manager import get_session_info, save_session_info
                session_key = os.path.splitext(name)[0]
                info = get_session_info(session_key)
                expected_id = info.get("user_id")
                if expected_id is not None and int(expected_id) != int(me.id):
                    await client.disconnect()
                    await _notify_failed_clone(
                        self,
                        session_key,
                        f"account ID mismatch (saved {expected_id}, got {me.id})",
                    )
                    logger.error(
                        "[CLONE] %s identity mismatch; session kept for review",
                        session_key,
                    )
                    continue
                save_session_info(
                    session_key,
                    info.get("phone") or getattr(me, "phone", "") or "",
                    "clone",
                    user_id=me.id,
                )
                self._session_health_alerted.discard(session_key)
                self._pending_session_health_alerts.pop(session_key, None)
                self.clone_clients.append(client)
                self.clone_names.append(name)
                logger.info(
                    f"[CLONE] ✓ {name}: {me.first_name} (@{me.username}, ID={me.id})"
                )

                if bridge_enabled and not bridge_join_was_completed(name):
                    logger.info(f"[BRIDGE-JOIN] [{name}] Joining…")
                    try:
                        from session_manager import auto_join_bridge
                        await auto_join_bridge(client, name)
                        await asyncio.sleep(2)
                    except Exception as e:
                        logger.error(
                            f"[BRIDGE-JOIN] [{name}] Failed: {e}"
                        )
                elif bridge_enabled:
                    logger.debug(
                        f"[BRIDGE-JOIN] [{name}] Already processed for this invite"
                    )

            except DEAD_SESSION_ERRORS as e:
                logger.error(
                    f"[CLONE] ✗ {name} DEAD ({type(e).__name__})"
                )
                if client:
                    try:
                        await client.disconnect()
                    except Exception:
                        pass
                if (
                    not _is_transient_telegram_error(e)
                    and await _telegram_latency_ms() is not None
                ):
                    await _notify_failed_clone(
                        self, name, type(e).__name__
                    )
            except Exception as e:
                logger.error(
                    f"[CLONE] ✗ Failed '{name}': "
                    f"{type(e).__name__}: {e}"
                )
                if (
                    not _is_transient_telegram_error(e)
                    and await _telegram_latency_ms() is not None
                ):
                    await _notify_failed_clone(
                        self, name, f"{type(e).__name__}: {e}"
                    )
                if client:
                    try:
                        await client.disconnect()
                    except Exception:
                        pass

        try:
            from privacy_engine import (
                apply_clone_defaults,
                apply_saved_main_photo_targets,
            )
            privacy_results = await apply_clone_defaults(self)
            logger.info(
                "[PRIVACY] Clone defaults applied: %s success, %s failed",
                privacy_results["success"],
                privacy_results["failed"],
            )
            main_privacy = await apply_saved_main_photo_targets(self)
            logger.info(
                "[PRIVACY] Main saved photo targets: %s applied, %s failed",
                main_privacy["applied"],
                main_privacy["failed"],
            )
        except Exception as e:
            logger.error("[PRIVACY] Default policy failed: %s", e, exc_info=True)



        try:
            from clone_settings.normal_mode_store import load_active_mode
            from clone_settings.profile_modes import apply_saved_mode

            mode = load_active_mode()
            self.normal_mode = mode == "normal"
            profile_results = await apply_saved_mode(self, mode=mode)
            logger.info(
                "[PROFILE-MODE] Startup %s profiles: %s applied, %s failed, "
                "%s unchanged or unconfigured",
                mode,
                profile_results["success"],
                profile_results["failed"],
                profile_results["skipped"],
            )
        except Exception as exc:
            logger.error(
                "[PROFILE-MODE] Saved profile apply failed: %s",
                exc,
                exc_info=True,
            )

        if (
            self._session_health_monitor_task is None
            or self._session_health_monitor_task.done()
        ):
            self._session_health_monitor_task = asyncio.create_task(
                self._monitor_clone_sessions(),
                name="clone-session-health-monitor",
            )
        return True

    async def _safe_disconnect_main(self):
        if self.main_client is not None:
            try:
                await self.main_client.disconnect()
            except Exception:
                pass
            self.main_client = None

    async def _resolve_admin_id(self):
        """Use the connected Main account as the sole administrator."""
        if self.main_client is None:
            self._admin_user_id = MAIN_USER_ID
            return
        try:
            main_user = await self.main_client.get_me()
            self._admin_user_id = main_user.id
            logger.info(
                "[AUTH] Main account is the sole admin: ID %s",
                self._admin_user_id,
            )
        except Exception as exc:
            logger.error("[AUTH] Cannot identify Main as admin: %s", exc)
            self._admin_user_id = MAIN_USER_ID

    async def _load_commander_identities(self):
        from commander_manager import (
            active_name,
            list_commanders,
            path_for,
            register_identity,
        )

        active = active_name()
        for name in list_commanders():
            if name == active:
                continue
            client = None
            try:
                session_path = path_for(name)
                client = TelegramClient(
                    str(session_path.with_suffix("")),
                    API_ID,
                    API_HASH,
                )
                await client.connect()
                if not await client.is_user_authorized():
                    await client.disconnect()
                    continue
                user = await client.get_me()
                self.commander_clients[name] = client
                register_identity(name, user.id)
                logger.info(
                    "[COMMANDER] %s identity loaded: ID %s",
                    name,
                    user.id,
                )
            except Exception as exc:
                logger.warning(
                    "[COMMANDER] Could not load %s: %s",
                    name,
                    exc,
                )
                if client is not None:
                    try:
                        await client.disconnect()
                    except Exception:
                        pass





    async def _resume_after_startup(self):
        await asyncio.sleep(3)
        pending_path = os.path.join(BASE_DIR, "sessions", "_pending_main_user_id")
        if os.path.isfile(pending_path):
            try:
                with open(pending_path, "r", encoding="utf-8") as pending_file:
                    expected_user_id = int(pending_file.read().strip())
                main_client = getattr(self, "main_client", None)
                account = await main_client.get_me() if main_client else None
                if account is None or account.id != expected_user_id:
                    actual_id = getattr(account, "id", None)
                    logger.warning(
                        "[RESUME] Loops remain paused until Main account %s is connected (current: %s)",
                        expected_user_id,
                        actual_id if actual_id is not None else "not connected",
                    )
                    return
                os.unlink(pending_path)
                logger.info("[RESUME] Main account verified; resuming saved tasks")
            except Exception as exc:
                logger.error("[RESUME] Could not verify pending Main account: %s", exc)
                return
        try:
            from handlers.go_handler import resume_join_job

            async def _resume_go_in_background():
                try:
                    await resume_join_job(self)
                except Exception as exc:
                    logger.error("[GO] Resume failed: %s", exc, exc_info=True)




            asyncio.create_task(
                _resume_go_in_background(), name="resume-go-join"
            )
        except Exception as exc:
            logger.error("[GO] Resume failed: %s", exc, exc_info=True)
        try:
            from handlers.send_handler import (
                resume_all_loops,
                resume_all_sequentials,
            )
            from handlers.click_handler import resume_all_hunt_clicks
            from handlers.dclick_handler import resume_persisted_dclicks
            from handlers.forward_handler import resume_persisted_forwards
            from handlers.rep_handler import resume_persisted_rep_jobs

            logger.info("=" * 60)
            logger.info("[RESUME] Starting resume of interrupted tasks…")
            logger.info("=" * 60)

            await resume_all_loops(self)
            await resume_all_sequentials(self)
            await resume_all_hunt_clicks(self)
            await resume_persisted_dclicks(self)
            await resume_persisted_forwards(self)
            await resume_persisted_rep_jobs(self)

            logger.info("[RESUME] ✓ All tasks resumed")
        except Exception as e:
            logger.error(f"[RESUME] ✗ Failed: {e}", exc_info=True)





    def _start_clone_manager(self):
        """Start Clone Manager inline bot in background."""
        try:
            from clone_settings import start_clone_manager
            start_clone_manager(self)
            logger.info("[CLONE-MGR] ✓ Clone Manager bot started")
        except Exception as e:
            logger.error(f"[CLONE-MGR] ✗ Failed to start: {e}")





    async def run(self):
        self._event_loop = asyncio.get_running_loop()
        set_api_automation(self)
        run_admin_api()


        asyncio.create_task(self._reload_watcher())


        try:
            success = await self.initialize()
        except Exception as e:
            success = False
            self.startup_error = f"Fatal init: {type(e).__name__}: {e}"
            logger.error(f"[INIT] ✗ {self.startup_error}", exc_info=True)

        if not success and await _telegram_latency_ms() is None:
            self._set_reload_requested()

        print_banner()

        if success and self.main_client is not None:
            try:
                register_all_handlers(self)
                logger.info("[HANDLERS] ✓ All handlers registered")


                try:
                    from state_persistence import (
                        init_state, cleanup_stale_state,
                    )
                    init_state()
                    cleanup_stale_state()
                    logger.info("[STATE] ✓ State persistence initialized")
                except Exception as e:
                    logger.error(f"[STATE] Init failed: {e}")


                asyncio.create_task(self._resume_after_startup())


                self._start_clone_manager()

                self.bot_running = True

                print_status_box([
                    f"{C.BGREEN}Admin{C.RESET}       : "
                    f"{C.BWHITE}Main account{C.RESET} "
                    f"(ID={self._admin_user_id})",
                    f"{C.BCYAN}Clones{C.RESET}      : "
                    f"{C.BWHITE}{len(self.clone_clients)}{C.RESET}",
                    f"{C.BYELLOW}Bridge{C.RESET}      : "
                    f"{C.BWHITE}{BRIDGE_GROUP}{C.RESET}",
                    f"{C.BCYAN}Clone Mgr{C.RESET}   : "
                    f"{C.BWHITE}@clone_manager_bot{C.RESET} "
                    f"{C.DIM}(inline settings){C.RESET}",
                    "",
                    f"{C.DIM}Bot is running.{C.RESET}",
                ], title="SYSTEM READY")

                try:
                    await self.main_client.run_until_disconnected()
                    await self._handle_unexpected_main_disconnect(
                        "main run loop ended"
                    )
                except Exception as e:
                    logger.error(f"[MAIN] Disconnected: {e}")
                    await self._handle_unexpected_main_disconnect(
                        f"{type(e).__name__}: {e}"
                    )


                await self._shutdown_event.wait()

            except Exception as e:
                logger.error(
                    f"[INIT] Handler setup failed: {e}", exc_info=True,
                )
                self.startup_error = str(e)
                self.bot_running = False





        if MAIN_USER_ID is not None:
            logger.info(
                "[CLONE-MGR] Starting session-setup bot in bootstrap mode"
            )
            self._start_clone_manager()
            if (
                self._main_recovery_monitor_task is None
                or self._main_recovery_monitor_task.done()
            ):
                self._main_recovery_monitor_task = asyncio.create_task(
                    self._monitor_main_recovery(),
                    name="main-session-recovery-monitor",
                )

        logger.warning("=" * 60)
        logger.warning(
            "Main account is offline — session setup bot may be available"
        )
        logger.warning("=" * 60)
        if self.startup_error:
            logger.warning(f"Reason: {self.startup_error}")
        logger.warning("")
        logger.warning("=" * 60)

        print_status_box([
            f"{C.BYELLOW}Status{C.RESET}      : "
            f"{C.BWHITE}Main session offline{C.RESET}",
            f"{C.BYELLOW}Reason{C.RESET}      : {C.DIM}"
            f"{(self.startup_error or 'Unknown')[:50]}…{C.RESET}",
            "",
            "",
        ], title="MAIN SESSION SETUP MODE")

        await self._shutdown_event.wait()





    async def shutdown(self):
        self._shutdown_requested = True
        self._shutdown_event.set()
        if self._shutdown_started:
            await self._shutdown_complete_event.wait()
            return
        self._shutdown_started = True
        logger.info("[INIT] Shutting down…")

        try:
            await self._shutdown_impl()
        finally:
            self._shutdown_complete_event.set()

    async def _shutdown_impl(self):
        if (
            self._session_health_monitor_task is not None
            and not self._session_health_monitor_task.done()
        ):
            self._session_health_monitor_task.cancel()
            try:
                await self._session_health_monitor_task
            except asyncio.CancelledError:
                pass

        if (
            self._main_recovery_task is not None
            and not self._main_recovery_task.done()
        ):
            self._main_recovery_task.cancel()
            try:
                await self._main_recovery_task
            except asyncio.CancelledError:
                pass

        if (
            self._main_recovery_monitor_task is not None
            and not self._main_recovery_monitor_task.done()
        ):
            self._main_recovery_monitor_task.cancel()
            try:
                await self._main_recovery_monitor_task
            except asyncio.CancelledError:
                pass

        if temp_main.active:
            temp_main.deactivate()
            self._temp_main_active = False
            self._temp_main_user_id = None


        try:
            from clone_settings.bot_core import stop_bot
            await stop_bot()
        except Exception:
            pass

        try:
            await self.loops.cancel_all()
        except Exception:
            pass

        for client in self.clone_clients:
            try:
                await client.disconnect()
            except Exception:
                pass

        if self.main_client:
            try:
                await self.main_client.disconnect()
            except Exception:
                pass

        logger.info("[INIT] ✓ Shutdown complete (state preserved for resume)")






async def main():
    try:
        validate_config()
    except Exception as e:
        logger.error(f"[CONFIG] ✗ Invalid config: {e}")
        sys.exit(1)

    bot = TelegramAutomation()
    try:
        await bot.run()
    except KeyboardInterrupt:
        logger.info(
            "[INIT] Keyboard interrupt — saving state and shutting down…"
        )
    except Exception as e:
        logger.error(f"[INIT] ✗ Fatal in main: {e}", exc_info=True)
    finally:
        await bot.shutdown()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\n[INIT] Forced exit")
        sys.exit(0)
