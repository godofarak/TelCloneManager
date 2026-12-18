"""Interactive first-run setup for the bot token and Main user ID."""

__TCM_FILE_HASH__ = "first_run_setup00008"

import os
import select
import shutil
import sys
import threading


_loading_stop = threading.Event()
_loading_thread = None
_loading_lock = threading.Lock()

_LOADING_GLYPHS = {
    "L": ("█    ", "█    ", "█    ", "█    ", "█████"),
    "O": (" ███ ", "█   █", "█   █", "█   █", " ███ "),
    "A": (" ███ ", "█   █", "█████", "█   █", "█   █"),
    "D": ("████ ", "█   █", "█   █", "█   █", "████ "),
    "I": ("█████", "  █  ", "  █  ", "  █  ", "█████"),
    "N": ("█   █", "██  █", "█ █ █", "█  ██", "█   █"),
    "G": (" ███ ", "█   █", "█  ██", "█   █", " ███ "),
}


def start_loading_animation():
    """Clear the terminal and show a large, one-second loading animation."""
    global _loading_thread
    if not sys.stdout.isatty():
        return
    if _loading_thread is not None and _loading_thread.is_alive():
        return

    _loading_stop.clear()
    _loading_thread = threading.Thread(
        target=_show_loading_animation,
        name="telclone-loading-screen",
        daemon=True,
    )
    _loading_thread.start()


def _show_loading_animation():
    art = tuple(
        "  ".join(_LOADING_GLYPHS[letter][row] for letter in "LOADING")
        for row in range(5)
    )
    art_width = len(art[0])
    frame = 0

    while not _loading_stop.is_set():
        columns, rows = shutil.get_terminal_size(fallback=(80, 24))
        top = max(1, (rows - 7) // 2)
        left = max(1, (columns - art_width) // 2)
        with _loading_lock:
            output = ["\033[2J\033[H\033[?25l"]
            for row, line in enumerate(art):
                output.append(
                    f"\033[{top + row};{left}H\033[1;36m{line}\033[0m"
                )
            dots = ["   ", "   ", "   "]
            dots[frame] = "."
            label = "Loading " + "".join(dots)
            label_left = max(1, (columns - len(label)) // 2)
            output.append(
                f"\033[{top + 6};{label_left}H\033[1;36m{label}\033[0m"
            )
            sys.stdout.write("".join(output))
            sys.stdout.flush()
        frame = (frame + 1) % 3
        _loading_stop.wait(1)


def stop_loading_animation():
    """Stop the loading screen and restore the cursor before startup logs."""
    global _loading_thread
    _loading_stop.set()
    thread = _loading_thread
    if thread is not None:
        thread.join(timeout=2)
        _loading_thread = None
    if sys.stdout.isatty():
        with _loading_lock:
            sys.stdout.write("\033[2J\033[H\033[?25h")
            sys.stdout.flush()


def _env_path():
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")


def ensure_dotenv():
    """Create a private project .env file on first launch."""
    path = _env_path()
    if not os.path.exists(path):
        with open(path, "a", encoding="utf-8"):
            pass
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return path


def _read_line(prompt, secret=False):
    """Read a line while recognizing Ctrl+Alt+C (ESC + Ctrl+C / Alt+C)."""
                                                                          
                                                                           
                                          
    gray = "\033[48;5;236m\033[38;5;255m"
    reset = "\033[0m"
    width = max(52, len(prompt) + 8)
    sys.stdout.write(
        f"\n{gray}┌{'─' * (width - 2)}┐{reset}\n"
        f"{gray}│ {prompt.ljust(width - 4)} │{reset}\n"
        f"{gray}│ "
    )
    sys.stdout.flush()
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        try:
            value = input()
        except (EOFError, KeyboardInterrupt):
            return None
        sys.stdout.write(f"{gray}└{'─' * (width - 2)}┘{reset}\n")
        return value

    import termios
    import tty

    fd = sys.stdin.fileno()
    previous = termios.tcgetattr(fd)
    chars = []
    try:
        tty.setraw(fd)
        while True:
            char = os.read(fd, 1).decode("utf-8", errors="ignore")
            if char in ("\r", "\n"):
                sys.stdout.write(f"\033[0m\r\n{gray}└{'─' * (width - 2)}┘{reset}\n")
                sys.stdout.flush()
                return "".join(chars)
            if char == "\x03":                                         
                sys.stdout.write(f"\033[0m\r\n{gray}└{'─' * (width - 2)}┘{reset}\n")
                sys.stdout.flush()
                return None
            if char == "\x1b":
                                                                          
                                                                    
                readable, _, _ = select.select([fd], [], [], 0.15)
                if readable:
                    following = os.read(fd, 1).decode("utf-8", errors="ignore")
                    if following in ("c", "C", "\x03"):
                        sys.stdout.write(f"\033[0m\r\n{gray}└{'─' * (width - 2)}┘{reset}\n")
                        sys.stdout.flush()
                        return None
                    if following:
                        chars.append(following)
                        sys.stdout.write("*" if secret else following)
                        sys.stdout.flush()
                continue
            if char in ("\x7f", "\b"):
                if chars:
                    chars.pop()
                    sys.stdout.write("\b \b")
                    sys.stdout.flush()
                continue
            if char.isprintable():
                chars.append(char)
                sys.stdout.write("*" if secret else char)
                sys.stdout.flush()
    finally:
        sys.stdout.write(reset)
        sys.stdout.flush()
        termios.tcsetattr(fd, termios.TCSADRAIN, previous)


def _confirm():
    while True:
        answer = input("Are you sure? (y/n): ").strip().lower()
        if answer in ("y", "yes"):
            return True
        if answer in ("n", "no"):
            return False


def _save_dotenv(values):
    path = ensure_dotenv()
    lines = []
    remaining = dict(values)
    if os.path.isfile(path):
        with open(path, "r", encoding="utf-8") as handle:
            for raw_line in handle:
                line = raw_line.rstrip("\n")
                if "=" in line and not line.lstrip().startswith("#"):
                    key = line.split("=", 1)[0].strip()
                    if key in remaining:
                        lines.append(f"{key}={remaining.pop(key)}")
                        continue
                lines.append(line)
    lines.extend(f"{key}={value}" for key, value in remaining.items())
    with open(path, "w", encoding="utf-8") as handle:
        handle.write("\n".join(lines).rstrip() + "\n")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def run_first_run_setup():
    """Collect and persist first-run credentials. Return False if cancelled."""
    ensure_dotenv()
    token_name = "BOT_TOKEN"
    user_name = "MAIN_USER_ID"

    token = os.environ.get(token_name, os.environ.get("CLONE_MANAGER_BOT_TOKEN", "")).strip()
    existing_user_id = os.environ.get(user_name, "").strip()
    if token and existing_user_id:
        _save_dotenv({token_name: token, user_name: existing_user_id})
        return True

    print("\n=== TelCloneManager setup ===")
    if not token:
        while True:
            print("Ctrl+Alt+C = cancel and back")
            entered = _read_line(
                "Enter the Telegram bot token from BotFather: ", secret=True
            )
            if entered is None:
                print("\nReturned to the main screen; setup cancelled.")
                return False
            if not entered.strip():
                continue
            if _confirm():
                token = entered.strip()
                break

    _save_dotenv({token_name: token})
    os.environ[token_name] = token

    while True:
        if existing_user_id:
            main_user_id = existing_user_id
            break
        print("\033[32mHint: Message @userinfobot to get your user ID.\033[0m")
        print("Ctrl+Alt+C = cancel and back")
        entered_id = _read_line("Enter the numeric user ID for the Main account: ")
        if entered_id is None:
            print("\nReturned to the main screen; setup cancelled.")
            return False
        entered_id = entered_id.strip()
        if not entered_id.isdigit():
            print("Please enter a numeric user ID.")
            continue
        if _confirm():
            main_user_id = entered_id
            break

    values = {user_name: main_user_id}
    _save_dotenv(values)
    for key, value in values.items():
        os.environ[key] = value
    os.environ[user_name] = main_user_id

    print("Saved credentials in the project .env file.")
    return True
