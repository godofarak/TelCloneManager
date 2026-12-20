__TCM_FILE_HASH__ = "cli_client00006"

import getpass
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
os.chdir(ROOT)


def load_dotenv():
    path = ROOT / ".env"
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    marker = chr(35)
    for line in lines:
        if not line.strip() or line.lstrip().startswith(marker) or "=" not in line:
            continue
        key, value = line.split("=", 1)
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        os.environ.setdefault(key.strip(), value)


load_dotenv()

from config import ADMIN_API_HOST, ADMIN_API_PORT, ADMIN_API_TOKEN

API_URL = f"http://{ADMIN_API_HOST}:{ADMIN_API_PORT}"
RED = "\033[91m"
GREEN = "\033[92m"
YELLOW = "\033[93m"
CYAN = "\033[96m"
RESET = "\033[0m"


def api_call(path, method="GET", payload=None, timeout=10):
    body = None if payload is None else json.dumps(payload).encode("utf-8")
    request = Request(
        API_URL + path,
        data=body,
        method=method,
        headers={
            "Authorization": f"Bearer {ADMIN_API_TOKEN}",
            "Content-Type": "application/json",
        },
    )
    try:
        with urlopen(request, timeout=timeout) as response:
            result = json.loads(response.read().decode("utf-8", "replace"))
            return result if isinstance(result, dict) else {"error": "Invalid API response"}
    except HTTPError as exc:
        try:
            data = json.loads(exc.read().decode("utf-8", "replace"))
            message = data.get("error") or data.get("message") or str(exc)
        except Exception:
            message = str(exc)
        return {"error": message, "status_code": exc.code}
    except (URLError, OSError, TimeoutError) as exc:
        return {"error": str(exc)}
    except (ValueError, TypeError) as exc:
        return {"error": str(exc)}


def read_cancelable(prompt, masked=False):
    if not sys.stdin.isatty():
        try:
            return getpass.getpass(prompt) if masked else input(prompt)
        except (EOFError, KeyboardInterrupt):
            return None
    try:
        import termios
        import tty
    except ImportError:
        try:
            return getpass.getpass(prompt) if masked else input(prompt)
        except (EOFError, KeyboardInterrupt):
            return None
    fd = sys.stdin.fileno()
    previous = termios.tcgetattr(fd)
    value = []
    sys.stdout.write(prompt)
    sys.stdout.flush()
    try:
        tty.setraw(fd)
        while True:
            char = sys.stdin.read(1)
            if char in ("\r", "\n"):
                sys.stdout.write("\n")
                sys.stdout.flush()
                return "".join(value)
            if char in ("\x03", "\x1b"):
                sys.stdout.write("\nCancelled.\n")
                sys.stdout.flush()
                return None
            if char in ("\x7f", "\x08"):
                if value:
                    value.pop()
                    sys.stdout.write("\b \b")
                    sys.stdout.flush()
                continue
            if char.isprintable():
                value.append(char)
                sys.stdout.write("*" if masked else char)
                sys.stdout.flush()
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, previous)


def write_env_value(key, value):
    path = ROOT / ".env"
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        lines = []
    updated = []
    found = False
    marker = chr(35)
    for line in lines:
        if line.lstrip().startswith(marker) or "=" not in line:
            updated.append(line)
            continue
        current_key = line.split("=", 1)[0].strip()
        if current_key == key:
            if not found:
                updated.append(f"{key}={value}")
                found = True
        else:
            updated.append(line)
    if not found:
        updated.append(f"{key}={value}")
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text("\n".join(updated) + "\n", encoding="utf-8")
    if path.exists():
        temporary.chmod(path.stat().st_mode & 0o777)
    else:
        temporary.chmod(0o600)
    os.replace(temporary, path)
    os.environ[key] = value


def restart_from_shell():
    script = ROOT / "shell.sh"
    if not script.is_file():
        print(f"{RED}shell.sh was not found.{RESET}")
        return False
    result = subprocess.run(["bash", str(script), "restart"], cwd=ROOT)
    if result.returncode:
        print(f"{RED}Shell restart failed with exit code {result.returncode}.{RESET}")
        return False
    print(f"{GREEN}Shell restart completed.{RESET}")
    return True


def stop_bot_and_wait():
    response = api_call("/bot/shutdown", method="POST")
    if response.get("error") or not response.get("success"):
        print(f"{RED}Could not stop the bot: {response.get('error', response.get('message', 'Unknown error'))}{RESET}")
        return False
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if api_call("/ping", timeout=1).get("error"):
            return True
        time.sleep(0.5)
    print(f"{RED}Bot did not shut down in time; no session files were changed.{RESET}")
    return False


def clear_persisted_loops():
    from state_persistence import get_all_loops, unregister_loop

    loops = get_all_loops()
    for item in loops.values():
        unregister_loop(int(item["chat_id"]), str(item["text"]))
    return len(loops)


def remove_active_main_session():
    from session_manager import delete_session, load_state

    name = load_state().get("active_main")
    if not name:
        return "No active Main session was registered."
    result = delete_session(name, "main")
    if result.get("success"):
        return result.get("message", "Main session deleted.")
    if "not found" in str(result.get("message", "")).lower():
        return "No Main session file was found."
    raise RuntimeError(result.get("message", "Could not delete the Main session."))


def change_admin_user_id():
    print(f"{RED}Changing the admin user ID will delete the active Main session and stop all saved loops.{RESET}")
    try:
        confirmed = input(f"{RED}Are you sure? [y/N]: {RESET}").strip().lower() == "y"
    except (EOFError, KeyboardInterrupt):
        print("Cancelled.")
        return
    if not confirmed:
        print("Cancelled.")
        return
    new_id = read_cancelable(
        f"New admin user ID (Ctrl+Alt+C to cancel): "
    )
    if new_id is None:
        return
    new_id = new_id.strip()
    if not re.fullmatch(r"[1-9][0-9]{0,19}", new_id):
        print(f"{RED}Enter a valid positive Telegram user ID.{RESET}")
        return
    if not stop_bot_and_wait():
        return
    try:
        stopped_loops = clear_persisted_loops()
        deleted = remove_active_main_session()
        write_env_value("MAIN_USER_ID", new_id)
    except Exception as exc:
        print(f"{RED}Could not apply the admin ID change: {exc}{RESET}")
        return
    print(f"{GREEN}{stopped_loops} persisted loop(s) stopped.{RESET}")
    print(f"{GREEN}{deleted}{RESET}")
    print(f"{GREEN}MAIN_USER_ID updated. Restarting from shell...{RESET}")
    restart_from_shell()


def change_bot_token():
    token = read_cancelable("New bot token (Ctrl+Alt+C to cancel): ", masked=True)
    if token is None:
        return
    token = token.strip()
    if not token or any(char.isspace() for char in token):
        print(f"{RED}Enter a valid non-empty bot token.{RESET}")
        return
    try:
        write_env_value("BOT_TOKEN", token)
    except OSError as exc:
        print(f"{RED}Could not save the bot token: {exc}{RESET}")
        return
    print(f"{GREEN}Bot token saved. Restarting from shell...{RESET}")
    restart_from_shell()


def shutdown_bot():
    response = api_call("/bot/shutdown", method="POST")
    if response.get("error") or not response.get("success"):
        print(f"{RED}Could not stop the bot: {response.get('error', response.get('message', 'Unknown error'))}{RESET}")
        return
    print(f"{GREEN}{response.get('message', 'Shutdown requested.')}{RESET}")


def main():
    commands = {
        "reload": restart_from_shell,
        "userid": change_admin_user_id,
        "token": change_bot_token,
        "shutdown": shutdown_bot,
    }
    if len(sys.argv) > 1:
        command = sys.argv[1].lower()
        action = commands.get(command)
        if action is None:
            raise SystemExit("Usage: cli_client.py [reload|userid|token|shutdown]")
        action()
        return
    actions = [
        ("1", "Shell reload", restart_from_shell),
        ("2", "Change admin user ID", change_admin_user_id),
        ("3", "Change bot token", change_bot_token),
        ("4", "Shut down bot", shutdown_bot),
    ]
    while True:
        print(f"\n{CYAN}TelCloneManager CLI{RESET}")
        for number, label, _ in actions:
            print(f"{number}. {label}")
        print("0. Exit")
        try:
            choice = input("Choose: ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\nBye.")
            return
        if choice == "0":
            return
        action = next((item[2] for item in actions if item[0] == choice), None)
        if action is None:
            print(f"{RED}Invalid choice.{RESET}")
            continue
        try:
            action()
        except KeyboardInterrupt:
            print("\nCancelled.")


if __name__ == "__main__":
    main()
