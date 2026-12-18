"""Terminal hotkeys for changing the configured bot administrator and token."""

__TCM_FILE_HASH__ = "terminal_controls00007"

import asyncio
import logging
import os
import select
import shutil
import sys
import termios
import threading
import time
import tty


logger = logging.getLogger("TG-Auto")


class TerminalControls:
    def __init__(self, automation):
        self.automation = automation
        self.loop = None
        self._stop = threading.Event()
        self._thread = None
        self._io_lock = threading.RLock()
        self._prompt_active = False
        self._prompt_title = ""
        self._prompt_value = ""
        self._prompt_secret = False
        self._network_status = ""
        self._wrapped_handlers = []
        self._old_terminal = None
        self._scroll_bottom = None

    def start(self):
        if self._thread is not None or not sys.stdin.isatty() or not sys.stdout.isatty():
            return
        self.loop = asyncio.get_running_loop()
        root = logging.getLogger()
        for handler in root.handlers:
            if not isinstance(handler, logging.StreamHandler):
                continue
            original = handler.emit

            def emit_with_footer(record, emit=original):
                with self._io_lock:
                    emit(record)
                    self._draw_locked()

            handler.emit = emit_with_footer
            self._wrapped_handlers.append((handler, original))
        self._stop.clear()
        self._configure_scroll_region()
        self._thread = threading.Thread(
            target=self._read_keys,
            name="telclone-terminal-controls",
            daemon=True,
        )
        self._thread.start()
        self._draw()

    def stop(self):
        self._stop.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2)
        self._thread = None
        for handler, original in self._wrapped_handlers:
            handler.emit = original
        self._wrapped_handlers.clear()
        if self._old_terminal is not None:
            try:
                termios.tcsetattr(sys.stdin.fileno(), termios.TCSADRAIN, self._old_terminal)
            except Exception:
                pass
            self._old_terminal = None
        if sys.stdout.isatty():
            with self._io_lock:
                sys.stdout.write("\033[r\033[?25h\n")
                sys.stdout.flush()
        self._scroll_bottom = None

    def _configure_scroll_region(self):
        if not sys.stdout.isatty():
            return
        _, rows = shutil.get_terminal_size(fallback=(80, 24))
        bottom = max(1, rows - 5)
        self._scroll_bottom = bottom
        with self._io_lock:
            sys.stdout.write(f"\033[1;{bottom}r\033[{bottom};1H")
            sys.stdout.flush()

    def _read_keys(self):
        fd = sys.stdin.fileno()
        try:
            self._old_terminal = termios.tcgetattr(fd)
            tty.setraw(fd)
            while not self._stop.is_set():
                ready, _, _ = select.select([fd], [], [], 0.25)
                if not ready:
                    continue
                char = os.read(fd, 1)
                if not char:
                    continue
                if char == b"\x03":
                    self.loop.call_soon_threadsafe(self.automation.request_shutdown)
                    continue
                if char != b"\x1b":
                    continue
                sequence = self._read_escape_sequence(fd)
                if sequence in (b"\t", b"i", b"I"):
                    self._run_prompt("userid")
                elif sequence in (b"\x02", b"b", b"B"):
                    self._run_prompt("token")
        except Exception:
            logger.error("[TERMINAL] Control-key listener stopped", exc_info=True)
        finally:
            if self._old_terminal is not None:
                try:
                    termios.tcsetattr(fd, termios.TCSADRAIN, self._old_terminal)
                except Exception:
                    pass
                self._old_terminal = None

    @staticmethod
    def _read_escape_sequence(fd):
        ready, _, _ = select.select([fd], [], [], 0.2)
        return os.read(fd, 1) if ready else b""

    def _run_prompt(self, kind):
        self._set_prompt("Are you sure? N/Y")
        answer = self._read_line()
        if answer is None or answer.strip().lower() not in {"y", "yes"}:
            self._finish_prompt("Cancelled")
            return

        if kind == "userid":
            self._set_prompt("Enter the new numeric Main user ID")
            value = self._read_line()
            if value is None:
                self._finish_prompt("Cancelled")
                return
            value = value.strip()
            if not value.isdigit() or int(value) <= 0:
                self._finish_prompt("Invalid numeric user ID")
                return
            operation = self._apply_main_user_id(value)
        else:
            self._set_prompt("Enter the new bot token", secret=True)
            value = self._read_line()
            if value is None:
                self._finish_prompt("Cancelled")
                return
            value = value.strip()
            if not value or any(character.isspace() for character in value):
                self._finish_prompt("Invalid bot token")
                return
            operation = self._apply_bot_token(value)

        if kind == "token":
            self._set_prompt("Checking token with Telegram...")
        else:
            self._set_prompt("Saving Main user ID...")
        try:
            future = asyncio.run_coroutine_threadsafe(operation, self.loop)
            result = future.result(timeout=45)
            self._finish_prompt(result or "Saved")
        except Exception as exc:
            self._finish_prompt(f"Could not save setting: {type(exc).__name__}")

    async def _apply_main_user_id(self, value):
        from first_run_setup import _save_dotenv
        import config
        from clone_settings import bot_core

        name = "MAIN_USER_ID"
        _save_dotenv({name: value})
        os.environ[name] = value
        config.MAIN_USER_ID = int(value)
        bot_core.MAIN_USER_ID = int(value)
        bot_core._admin_user_id = int(value)
        import main as main_module
        main_module.MAIN_USER_ID = int(value)
        self.automation._admin_user_id = int(value)
        if not getattr(self.automation, "main_available", False):
            await bot_core.send_main_offline_notice(self.automation)
        return "Main user ID saved"

    async def _apply_bot_token(self, value):
        from first_run_setup import _save_dotenv
        import config
        from clone_settings import bot_core

        await asyncio.to_thread(bot_core._get_bot_username_sync, value)
        name = "BOT_TOKEN"
        _save_dotenv({name: value})
        os.environ[name] = value
        config.CLONE_MANAGER_BOT_TOKEN = value
        bot_core.CLONE_MANAGER_BOT_TOKEN = value
        was_running = bot_core.get_bot_client() is not None
        if was_running:
            await bot_core.stop_bot()
            bot_core.run_clone_manager_bot(self.automation)
        return "Bot token saved"

    def _set_prompt(self, title, secret=False):
        self._prompt_title = title
        self._prompt_value = ""
        self._prompt_secret = secret
        self._prompt_active = True
        self._draw()

    def _read_line(self):
        fd = sys.stdin.fileno()
        value = []
        while not self._stop.is_set():
            ready, _, _ = select.select([fd], [], [], 0.25)
            if not ready:
                continue
            char = os.read(fd, 1).decode("utf-8", errors="ignore")
            if char in ("\r", "\n"):
                return "".join(value)
            if char == "\x03":
                return None
            if char == "\x1b":
                following = self._read_escape_sequence(fd)
                if following in (b"c", b"C", b"\x03"):
                    return None
                continue
            if char in ("\x7f", "\b"):
                if value:
                    value.pop()
                    self._prompt_value = "".join(value)
                    self._draw()
                continue
            if char.isprintable():
                value.append(char)
                self._prompt_value = "".join(value)
                self._draw()
        return None

    def _finish_prompt(self, message):
        self._prompt_title = message
        self._prompt_value = ""
        self._prompt_secret = False
        self._draw()
        time.sleep(1.2)
        self._prompt_active = False
        self._draw()

    def _draw(self):
        with self._io_lock:
            self._draw_locked()

    def set_network_status(self, status):
        self._network_status = str(status or "")
        self._draw()

    def _draw_locked(self):
        if not sys.stdout.isatty():
            return
        columns, rows = shutil.get_terminal_size(fallback=(80, 24))
        width = max(4, columns)
        scroll_bottom = max(1, rows - 5)
        if self._scroll_bottom != scroll_bottom:
            self._scroll_bottom = scroll_bottom
            sys.stdout.write(
                f"\033[1;{scroll_bottom}r\033[{scroll_bottom};1H"
            )
        gray = "\033[48;5;236m\033[38;5;255m"
        reset = "\033[0m"
        if self._prompt_active:
            text = self._prompt_title
            value = "*" * len(self._prompt_value) if self._prompt_secret else self._prompt_value
            hint = "Ctrl+Alt+C = cancel"
            rows_to_draw = [
                "┌" + "─" * (width - 2) + "┐",
                "│ " + text[:width - 4].ljust(width - 4) + " │",
                "│ " + value[-(width - 4):].ljust(width - 4) + " │",
                "│ " + hint.ljust(width - 4) + " │",
            ]
        else:
            left = "Ctrl+Alt+I = change main userid"
            right = "Ctrl+Alt+B = change bot token"
            gap = max(1, width - len(left) - len(right) - 4)
            middle = "│ " + left + " " * gap + right + " │"
            rows_to_draw = [
                "┌" + "─" * (width - 2) + "┐",
                middle[:width].ljust(width),
                ("│ " + self._network_status[:width - 4].ljust(width - 4) + " │")
                if self._network_status
                else "│" + " " * (width - 2) + "│",
                "└" + "─" * (width - 2) + "┘",
            ]
        top = max(1, rows - len(rows_to_draw) + 1)
        for index, line in enumerate(rows_to_draw):
            row = min(rows, top + index)
            sys.stdout.write(
                f"\033[{row};1H\033[2K{gray}{line[:width].ljust(width)}{reset}"
            )
        sys.stdout.write(f"\033[{scroll_bottom};1H\033[?25h")
        sys.stdout.flush()
