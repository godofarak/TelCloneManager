#!/usr/bin/env bash
# __TCM_FILE_HASH__ = "launch00003"
set -Eeuo pipefail

ROOT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
PYTHON_BIN="${TCM_PYTHON_EXECUTABLE:-$(command -v python3.14 || command -v python3)}"
cd "$ROOT_DIR"

if ! command -v screen >/dev/null 2>&1; then
    echo "GNU screen is required. Install screen, then run main.py again." >&2
    exit 1
fi
if [[ -z "$PYTHON_BIN" || ! -x "$PYTHON_BIN" ]]; then
    echo "Could not find a working Python interpreter." >&2
    exit 1
fi

has_screen() {
    screen -ls 2>/dev/null | awk -v name="$1" \
        '$1 ~ /^[0-9]+\./ {sub(/^[0-9]+\./, "", $1); if ($1 == name) found=1} END {exit !found}'
}

find_script_pids() {
    local script="$1" proc_dir arg cwd
    local -a args
    for proc_dir in /proc/[0-9]*; do
        [[ -r "$proc_dir/cmdline" ]] || continue
        args=()
        mapfile -d '' -t args < "$proc_dir/cmdline" 2>/dev/null || true
        ((${#args[@]} > 1)) || continue
        cwd="$(readlink -f "$proc_dir/cwd" 2>/dev/null || true)"
        for arg in "${args[@]:1}"; do
            if [[ "$arg" == "$ROOT_DIR/$script" || ( "$arg" == "$script" && "$cwd" == "$ROOT_DIR" ) ]]; then
                printf '%s\n' "${proc_dir##*/}"
                break
            fi
        done
    done
}

stop_script_processes() {
    local script="$1" pid parent
    local -a pids
    mapfile -t pids < <(find_script_pids "$script")
    for pid in "${pids[@]}"; do
        parent="$(awk '/^PPid:/ {print $2}' "/proc/$pid/status" 2>/dev/null || true)"
        kill -TERM "$pid" 2>/dev/null || true
        if [[ "$parent" =~ ^[0-9]+$ && "$parent" -gt 1 ]]; then
            kill -TERM "$parent" 2>/dev/null || true
        fi
    done
}

start_screen() {
    local name="$1" script="$2" logfile="$3" attempt
    local -a live_pids
    mapfile -t live_pids < <(find_script_pids "$script")
    if has_screen "$name"; then
        if ((${#live_pids[@]})); then
            return 0
        fi
        screen -S "$name" -X quit >/dev/null 2>&1 || true
        sleep 1
    elif ((${#live_pids[@]})); then
        echo "$script is already running as PID(s) ${live_pids[*]}; not starting a duplicate."
        return 2
    fi

    mkdir -p "$ROOT_DIR/logs"
    if [[ "$script" == "bot.py" ]]; then
        : > "$ROOT_DIR/logs/$logfile"
    fi
    screen -dmS "$name" -L -Logfile "$ROOT_DIR/logs/$logfile" \
        bash -c 'cd "$1" && exec "$2" -u "$1/$3"' _ "$ROOT_DIR" "$PYTHON_BIN" "$script"

    for attempt in {1..10}; do
        if has_screen "$name"; then
            return 0
        fi
        sleep 0.1
    done
    mapfile -t live_pids < <(find_script_pids "$script")
    if ((${#live_pids[@]})); then
        echo "GNU screen started $script as PID(s) ${live_pids[*]}, but its session socket is unavailable."
        echo "Logs are being written to $ROOT_DIR/logs/$logfile"
        return 2
    fi
    echo "GNU screen could not keep $script running; see $ROOT_DIR/logs/$logfile" >&2
    return 1
}

follow_logs() {
    local logfile="$1" from_start="$2" loading="$3"
    local line frame=0 interrupted=0 log_pid log_fd
    local -a frames=("LOADING" "LOADING." "LOADING. ." "LOADING. . .")
    trap 'interrupted=1' INT
    if [[ "$from_start" == "yes" ]]; then
        coproc TCM_LOG_STREAM { tail -n +1 -F "$logfile"; }
    else
        coproc TCM_LOG_STREAM { tail -n 100 -F "$logfile"; }
    fi
    log_pid="$TCM_LOG_STREAM_PID"
    log_fd="${TCM_LOG_STREAM[0]}"
    while (( ! interrupted )); do
        if IFS= read -r -t 0.15 -u "$log_fd" line; then
            if [[ "$loading" == "yes" ]]; then
                printf '\r\033[2K'
                loading="no"
            fi
            printf '%s\n' "$line"
            continue
        fi
        if [[ "$loading" == "yes" ]]; then
            printf '\r\033[2K%s' "${frames[$frame]}"
            frame=$(( (frame + 1) % ${#frames[@]} ))
            if [[ -z "$(find_script_pids bot.py)" ]]; then
                printf '\r\033[2KBot stopped before producing its first log line.\n'
                loading="no"
                break
            fi
        fi
        if ! kill -0 "$log_pid" 2>/dev/null; then
            break
        fi
    done
    if [[ "$loading" == "yes" ]]; then
        printf '\r\033[2K'
    fi
    kill -TERM "$log_pid" 2>/dev/null || true
    wait "$log_pid" 2>/dev/null || true
    trap - INT
}

restart_bot() {
    screen -S telegram -X quit >/dev/null 2>&1 || true
    stop_script_processes bot.py
    sleep 1
    start_screen telegram bot.py telegram.log
}

shutdown_bot() {
    screen -S updater -X quit >/dev/null 2>&1 || true
    screen -S telegram -X quit >/dev/null 2>&1 || true
    stop_script_processes updater.py
    stop_script_processes bot.py
}

if start_screen updater updater.py updater.log; then
    updater_result=0
else
    updater_result=$?
fi
if ((updater_result == 1)); then
    exit 1
fi
bot_was_running=0
if [[ -n "$(find_script_pids bot.py)" ]]; then
    bot_was_running=1
fi
if start_screen telegram bot.py telegram.log; then
    bot_result=0
else
    bot_result=$?
fi
if ((bot_result == 1)); then
    screen -S updater -X quit >/dev/null 2>&1 || true
    stop_script_processes updater.py
    exit 1
fi

show_loading="yes"
from_start="yes"
if ((bot_was_running)); then
    printf 'Bot is already running. Would you like to restart it, view live logs, or shut it down?\n'
    printf '[R]estart  [L]ive logs  [S]hut down  [Q]uit: '
    IFS= read -r choice || choice="q"
    case "${choice,,}" in
        r|restart)
            if ! restart_bot; then
                echo "Bot restart failed. Check $ROOT_DIR/logs/telegram.log" >&2
                exit 1
            fi
            show_loading="yes"
            from_start="yes"
            ;;
        l|live|logs)
            show_loading="no"
            from_start="no"
            ;;
        s|stop|shutdown)
            shutdown_bot
            printf 'Bot and updater stopped.\n'
            exit 0
            ;;
        *)
            exit 0
            ;;
    esac
fi

follow_logs "$ROOT_DIR/logs/telegram.log" "$from_start" "$show_loading"
