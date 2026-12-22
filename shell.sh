#!/usr/bin/env bash
# __TCM_FILE_HASH__ = "shell00008"
set -Eeuo pipefail

launch_mode() {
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

stop_bot() {
    local attempt
    screen -S telegram -X stuff $'\003' >/dev/null 2>&1 || true
    for attempt in {1..100}; do
        if [[ -z "$(find_script_pids bot.py)" ]]; then
            break
        fi
        sleep 0.2
    done
    if [[ -n "$(find_script_pids bot.py)" ]]; then
        stop_script_processes bot.py
        sleep 1
    fi
    screen -S telegram -X quit >/dev/null 2>&1 || true
}

restart_bot() {
    stop_bot
    start_screen telegram bot.py telegram.log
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
    printf 'Bot is already running. Would you like to restart it or view live logs?\n'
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
        s|shutdown|stop)
            stop_bot
            printf 'Bot shut down.\n'
            exit 0
            ;;
        *)
            exit 0
            ;;
    esac
fi

follow_logs "$ROOT_DIR/logs/telegram.log" "$from_start" "$show_loading"
}

restart_mode() {
    local root_dir python_bin
    root_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
    python_bin="${TCM_PYTHON_EXECUTABLE:-$(command -v python3.14 || command -v python3)}"
    cd "$root_dir"
    screen -S telegram -X stuff $'\003' >/dev/null 2>&1 || true
    for _ in {1..100}; do
        pgrep -f "^${python_bin} -u ${root_dir}/bot.py$" >/dev/null 2>&1 || break
        sleep 0.2
    done
    if pgrep -f "^${python_bin} -u ${root_dir}/bot.py$" >/dev/null 2>&1; then
        pkill -INT -f "^${python_bin} -u ${root_dir}/bot.py$" >/dev/null 2>&1 || true
        for _ in {1..50}; do
            pgrep -f "^${python_bin} -u ${root_dir}/bot.py$" >/dev/null 2>&1 || break
            sleep 0.2
        done
    fi
    if pgrep -f "^${python_bin} -u ${root_dir}/bot.py$" >/dev/null 2>&1; then
        pkill -TERM -f "^${python_bin} -u ${root_dir}/bot.py$" >/dev/null 2>&1 || true
        sleep 1
    fi
    screen -S telegram -X quit >/dev/null 2>&1 || true
    mkdir -p "$root_dir/logs"
    if command -v screen >/dev/null 2>&1; then
        screen -dmS telegram -L -Logfile "$root_dir/logs/telegram.log" \
            bash -c 'cd "$1" && exec "$2" -u "$1/bot.py"' _ "$root_dir" "$python_bin"
    else
        nohup "$python_bin" -u "$root_dir/bot.py" \
            >>"$root_dir/runtime.stdout.log" 2>>"$root_dir/runtime.stderr.log" </dev/null &
    fi
}

shutdown_mode() {
    local root_dir python_bin
    root_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
    python_bin="${TCM_PYTHON_EXECUTABLE:-$(command -v python3.14 || command -v python3)}"
    cd "$root_dir"
    screen -S telegram -X stuff $'\003' >/dev/null 2>&1 || true
    for _ in {1..100}; do
        pgrep -f "^${python_bin} -u ${root_dir}/bot.py$" >/dev/null 2>&1 || break
        sleep 0.2
    done
    if pgrep -f "^${python_bin} -u ${root_dir}/bot.py$" >/dev/null 2>&1; then
        pkill -INT -f "^${python_bin} -u ${root_dir}/bot.py$" >/dev/null 2>&1 || true
        for _ in {1..50}; do
            pgrep -f "^${python_bin} -u ${root_dir}/bot.py$" >/dev/null 2>&1 || break
            sleep 0.2
        done
    fi
    if pgrep -f "^${python_bin} -u ${root_dir}/bot.py$" >/dev/null 2>&1; then
        pkill -TERM -f "^${python_bin} -u ${root_dir}/bot.py$" >/dev/null 2>&1 || true
    fi
    screen -S telegram -X quit >/dev/null 2>&1 || true
    printf 'Bot shut down.\n'
}

update_mode() {

ROOT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
REPOSITORY="${UPDATER_REPOSITORY:-https://github.com/godofarak/TelCloneManager}"
BRANCH="${UPDATER_BRANCH:-main}"
MAIN_SCREEN="${MAIN_SCREEN_NAME:-telegram}"
PYTHON_BIN="${PYTHON_BIN:-}"
START_COMMAND="${MAIN_START_COMMAND:-}"
BACKUP_ROOT="${ROOT_DIR}/.update_backups"
PROGRESS_FILE="${ROOT_DIR}/.update_progress.log"
DEPENDENCY_LOG="${ROOT_DIR}/dependency_update_error.txt"
STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
WORK_DIR="$(mktemp -d -t telclonemanager-update.XXXXXX)"
ARCHIVE="${WORK_DIR}/source.zip"
EXTRACT_DIR="${WORK_DIR}/extract"
BACKUP_DIR="${BACKUP_ROOT}/${STAMP}"
INSTALLED_FILES=()
CHANGED_FILES=()
REMOVED_FILES=()
MANAGED_INVENTORY="${ROOT_DIR}/.update_managed_files.txt"
REMOTE_FILE_LIST="${WORK_DIR}/remote-files.txt"
PREVIOUS_FILE_LIST="${WORK_DIR}/previous-files.txt"
BOOTSTRAP_MANAGED_FILES="$(cat <<'TCM_MANAGED_FILES'
.gitignore
LICENSE
NOTICE
README.md
admin_api.py
bot_runner.py
bot.py
bridge.py
cli_client.py
cli_client_clean.py
click_engine.py
click_hunter.py
clone_settings/__init__.py
clone_settings/actions/__init__.py
clone_settings/actions/all_actions.py
clone_settings/actions/bulk_actions.py
clone_settings/actions/group_actions.py
clone_settings/actions/loop_actions.py
clone_settings/actions/privacy_actions.py
clone_settings/actions/profile_actions.py
clone_settings/bot_core.py
clone_settings/callback_handler.py
clone_settings/inline_handler.py
clone_settings/menus/__init__.py
clone_settings/menus/analytics_menu.py
clone_settings/menus/bulk_actions.py
clone_settings/menus/clone_detail.py
clone_settings/menus/clone_list.py
clone_settings/menus/clone_mode.py
clone_settings/menus/config_menu.py
clone_settings/menus/main_menu.py
clone_settings/menus/normal_mode.py
clone_settings/menus/privacy_menu.py
clone_settings/menus/profile_menu.py
clone_settings/menus/safety_menu.py
clone_settings/menus/session_settings.py
clone_settings/menus/status_menu.py
clone_settings/menus/template.py
clone_settings/normal_access.py
clone_settings/normal_mode_store.py
clone_settings/profile_modes.py
clone_settings/utils/__init__.py
clone_settings/utils/formatters.py
clone_settings/utils/keyboards.py
colors.py
command_footer.py
command_parser.py
commander_manager.py
condition_engine.py
config.py
convert.py
entity_resolver.py
first_run_setup.py
handlers/__init__.py
handlers/access_handler.py
handlers/all_handler.py
handlers/back_handler.py
handlers/bot_interaction_handler.py
handlers/chatid_handler.py
handlers/click_handler.py
handlers/dclick_handler.py
handlers/direct_click_handler.py
handlers/forward_handler.py
handlers/go_handler.py
handlers/media_handler.py
handlers/mirror_handler.py
handlers/mode_handler.py
handlers/mute_handler.py
handlers/pool_handler.py
handlers/privacy_handler.py
handlers/react_handler.py
handlers/rep_handler.py
handlers/reply_handler.py
handlers/send_handler.py
handlers/setprof_handler.py
handlers/status_handler.py
handlers/stop_handler.py
handlers/temp_main_handler.py
hashforupdate
internal_api.py
launch.sh
logger_setup.py
loop_manager.py
main.py
media_manager.py
message_sender.py
power_monitor.py
privacy_apply_state.py
privacy_engine.py
privacy_targets.py
profile_manager.py
progress_bar.py
react_engine.py
requirements.txt
session_loader.py
session_manager.py
state_persistence.py
telremove.py
temp_main_manager.py
terminal_controls.py
update.sh
updater.py
updater_clean.py
watermark_engine.py
TCM_MANAGED_FILES
)"

cleanup() { rm -rf -- "${WORK_DIR}"; }
trap cleanup EXIT
die() { progress "ERROR: $*"; printf 'ERROR: %s\n' "$*" >&2; exit 1; }
progress() { printf '%s\n' "$*" | tee -a "${PROGRESS_FILE}"; }
require_command() { command -v "$1" >/dev/null 2>&1 || die "Required command not found: $1"; }

is_runtime_path() {
    case "$1" in
        .env|.env.*|.update*|.updater.pid|.update_managed_files.txt|\
        sessions|sessions/*|logs|logs/*|clone_settings/normal_mode_data|\
        clone_settings/normal_mode_data/*|__pycache__/*|*/__pycache__/*|\
        *.pyc|*.pyo|*.session|*.session-journal|*.sqlite3|*.sqlite3-*|\
        venv|venv/*|.venv|.venv/*|.git|.git/*)
            return 0
            ;;
    esac
    return 1
}

detect_python() {
    local candidate version pid exe base
    if [[ -z "${PYTHON_BIN}" && -n "${TCM_PYTHON_EXECUTABLE:-}" ]]; then
        PYTHON_BIN="${TCM_PYTHON_EXECUTABLE}"
    fi
    if [[ -n "${PYTHON_BIN}" ]]; then
        if [[ -x "${PYTHON_BIN}" ]]; then
            version="$(${PYTHON_BIN} --version 2>&1 || true)"
            [[ "${version}" == Python\ * ]] && return
        elif candidate="$(command -v "${PYTHON_BIN}" 2>/dev/null || true)" && [[ -n "${candidate}" ]]; then
            version="$(${candidate} --version 2>&1 || true)"
            if [[ "${version}" == Python\ * ]]; then
                PYTHON_BIN="${candidate}"
                return
            fi
        fi
        PYTHON_BIN=""
    fi
    while read -r pid; do
        [[ -n "${pid}" && -e "/proc/${pid}/exe" ]] || continue
        exe="$(readlink -f "/proc/${pid}/exe" 2>/dev/null || true)"
        base="$(basename "${exe}")"
        [[ "${base}" == python || "${base}" == python[0-9]* ]] || continue
        version="$(${exe} --version 2>&1 || true)"
        if [[ "${version}" == Python\ * ]]; then
            PYTHON_BIN="${exe}"
            return
        fi
    done < <(pgrep -f '[p]ython.*(main|bot|updater)\.py' || true)

    for candidate in /opt/python3.14/bin/python3.14 /usr/local/bin/python3 /usr/bin/python3 /usr/bin/python; do
        [[ -x "${candidate}" ]] || continue
        version="$(${candidate} --version 2>&1 || true)"
        if [[ "${version}" == Python\ * ]]; then
            PYTHON_BIN="${candidate}"
            return
        fi
    done
    die "Could not find a usable Python interpreter for Main"
}

archive_key() {
    local relative="$1"
    if [[ "${relative}" == "requirements.txt" ]]; then
        printf 'requirements'
    elif [[ "${relative}" == "shell.sh" ]]; then
        printf 'shell'
    else
        printf '%s' "${relative%.py}" | sed 's#/#__#g'
    fi
}

expected_hash() {
    local key="$1" file="$2"
    awk -F= -v wanted="${key}" '$1 == wanted {print $2; found=1; exit} END {if (!found) exit 1}' "${file}"
}

local_hash() {
    local file="$1" root="${2:-${ROOT_DIR}}"
    if [[ "${file}" == "requirements.txt" ]]; then
        sed -n 's/^# TCM_REQUIREMENTS_HASH=\([0-9]\{10\}\)$/\1/p' "${root}/${file}" | head -n 1
    elif [[ "${file}" == "shell.sh" ]]; then
        sed -n 's/^# __TCM_FILE_HASH__ = "\([[:alnum:]_]*\)"$/\1/p' "${root}/${file}" | head -n 1
    else
        sed -n 's/^__TCM_FILE_HASH__ = "\([[:alnum:]_]*\)"$/\1/p' "${root}/${file}" | head -n 1
    fi
}

restore_backup() {
    [[ -d "${BACKUP_DIR}" ]] || return 0
    for relative in "${INSTALLED_FILES[@]}"; do
        local destination="${ROOT_DIR}/${relative}"
        local saved="${BACKUP_DIR}/${relative}"
        if [[ -f "${saved}" ]]; then
            mkdir -p -- "$(dirname -- "${destination}")"
            cp -p -- "${saved}" "${destination}"
        else
            rm -f -- "${destination}"
        fi
    done
}

main_pids() {
    local proc_dir pid process_cwd command_line
    for proc_dir in /proc/[0-9]*; do
        [[ -r "${proc_dir}/cmdline" && -e "${proc_dir}/cwd" ]] || continue
        pid="${proc_dir##*/}"
        process_cwd="$(readlink -f "${proc_dir}/cwd" 2>/dev/null || true)"
        [[ "${process_cwd}" == "${ROOT_DIR}" ]] || continue
        command_line="$(tr '\0' ' ' < "${proc_dir}/cmdline" 2>/dev/null || true)"
        [[ "${command_line}" =~ (^|[[:space:]])([^[:space:]]*/)?(main|bot)\.py([[:space:]]|$) ]] || continue
        printf '%s\n' "${pid}"
    done
}

restart_main() {
    local python_for_main="${PYTHON_BIN}"
    local command="${START_COMMAND:-${python_for_main} -u bot.py >> runtime.stdout.log 2>> runtime.stderr.log}"
    local pid found screen_ready
    local -a old_pids=()
    mapfile -t old_pids < <(main_pids)

    if command -v screen >/dev/null 2>&1; then
        screen -S "${MAIN_SCREEN}" -X quit >/dev/null 2>&1 || true
    fi

    for pid in "${old_pids[@]}"; do
        kill -TERM "${pid}" 2>/dev/null || true
    done
    for _ in $(seq 1 20); do
        found=0
        while IFS= read -r pid; do
            [[ -n "${pid}" ]] && found=1
        done < <(main_pids)
        [[ "${found}" -eq 0 ]] && break
        sleep 1
    done
    while IFS= read -r pid; do
        [[ -n "${pid}" ]] && kill -KILL "${pid}" 2>/dev/null || true
    done < <(main_pids)
    for _ in $(seq 1 5); do
        [[ -z "$(main_pids)" ]] && break
        sleep 1
    done
    if [[ -n "$(main_pids)" ]]; then
        progress "ERROR: Existing Main process could not be stopped."
        return 1
    fi

    if command -v screen >/dev/null 2>&1; then
        mkdir -p -- "${ROOT_DIR}/logs"
        screen -dmS "${MAIN_SCREEN}" -L -Logfile "${ROOT_DIR}/logs/telegram.log" \
            bash -c "cd $(printf '%q' "${ROOT_DIR}") && exec ${command}" || return 1
        progress "Restart mode: GNU screen (${MAIN_SCREEN}) via shell.sh"
    else
        nohup bash -lc "cd $(printf '%q' "${ROOT_DIR}") && exec ${command}" \
            </dev/null >/dev/null 2>&1 &
        progress "Restart mode: background process (Termux session)"
    fi

    for _ in $(seq 1 30); do
        screen_ready=1
        if command -v screen >/dev/null 2>&1; then
            screen -ls 2>/dev/null | awk -v name="${MAIN_SCREEN}" \
                '$1 ~ /^[0-9]+\./ {sub(/^[0-9]+\./, "", $1); if ($1 == name) found=1} END {exit !found}' \
                || screen_ready=0
        fi
        if [[ "${screen_ready}" -eq 1 ]] && [[ -n "$(main_pids)" ]]; then
            sleep 3
            if [[ "${screen_ready}" -eq 1 ]] && [[ -n "$(main_pids)" ]]; then
                return 0
            fi
        fi
        sleep 1
    done
    return 1
}

require_command curl
require_command unzip
require_command find
require_command awk
require_command cmp
detect_python
: > "${PROGRESS_FILE}"
progress "Using Python interpreter: ${PYTHON_BIN}"
"${PYTHON_BIN}" --version | tee -a "${PROGRESS_FILE}"

progress "Downloading ${REPOSITORY} (${BRANCH})..."
mkdir -p -- "${EXTRACT_DIR}"
while true; do
    rm -f -- "${ARCHIVE}"
    if http_status="$(curl --fail --silent --show-error --location --retry 3 \
        --connect-timeout 20 --max-time 180 \
        "${REPOSITORY}/archive/refs/heads/${BRANCH}.zip" --output "${ARCHIVE}" \
        --write-out '%{http_code}')"; then
        break
    fi
    if [[ "${http_status:-000}" =~ ^(400|401|404|410)$ ]]; then
        die "GitHub rejected the source download with HTTP ${http_status}"
    fi
    progress "GitHub connection failed; retrying the download in 60 seconds..."
    sleep 60
done
unzip -q -- "${ARCHIVE}" -d "${EXTRACT_DIR}"
SOURCE_ROOT=""
for candidate in "${EXTRACT_DIR}"/*; do
    [[ -d "${candidate}" ]] || continue
    SOURCE_ROOT="${candidate}"
    break
done
[[ -n "${SOURCE_ROOT}" ]] || die "Could not identify the archive root"
[[ -f "${SOURCE_ROOT}/hashforupdate" ]] || die "hashforupdate is missing from the update archive"

progress "Checking Python syntax..."
while IFS= read -r -d '' source_file; do
    relative="${source_file#"${SOURCE_ROOT}/"}"
    if ! syntax_error="$(${PYTHON_BIN} -m py_compile "${source_file}" 2>&1)"; then
        progress "ERROR: Syntax check failed: ${relative}"
        progress "${syntax_error}"
        die "Syntax check failed: ${relative}"
    fi
done < <(find "${SOURCE_ROOT}" -type f -name '*.py' -print0)

while IFS= read -r -d '' source_file; do
    relative="${source_file#"${SOURCE_ROOT}/"}"
    if is_runtime_path "${relative}"; then
        continue
    fi
    printf '%s\n' "${relative}" >> "${REMOTE_FILE_LIST}"
    key="$(archive_key "${relative}")"
    expected="$(expected_hash "${key}" "${SOURCE_ROOT}/hashforupdate" || true)"
    source_marker=""
    if [[ "${relative}" == "requirements.txt" || "${relative}" == "shell.sh" || "${relative}" == *.py ]]; then
        source_marker="$(local_hash "${relative}" "${SOURCE_ROOT}")"
    fi
    if [[ -n "${expected}" && "${source_marker}" != "${expected}" ]]; then
        die "Source marker mismatch or missing marker for ${relative} (${key})"
    fi
    if [[ ! -f "${ROOT_DIR}/${relative}" ]] || ! cmp -s -- "${source_file}" "${ROOT_DIR}/${relative}"; then
        CHANGED_FILES+=("${relative}")
    fi
done < <(find "${SOURCE_ROOT}" -type f -print0)

sort -u -o "${REMOTE_FILE_LIST}" "${REMOTE_FILE_LIST}"
if [[ -f "${MANAGED_INVENTORY}" ]]; then
    cp -- "${MANAGED_INVENTORY}" "${PREVIOUS_FILE_LIST}"
else
    printf '%s\n' "${BOOTSTRAP_MANAGED_FILES}" > "${PREVIOUS_FILE_LIST}"
fi
sort -u -o "${PREVIOUS_FILE_LIST}" "${PREVIOUS_FILE_LIST}"
while IFS= read -r relative; do
    [[ -n "${relative}" ]] || continue
    if [[ "${relative}" == /* || "${relative}" == ".." || "${relative}" == ../* || "${relative}" == */../* || "${relative}" == */.. ]]; then
        die "Invalid path in managed file inventory"
    fi
    if ! grep -Fqx -- "${relative}" "${REMOTE_FILE_LIST}" \
        && { [[ -f "${ROOT_DIR}/${relative}" ]] || [[ -L "${ROOT_DIR}/${relative}" ]]; }; then
        REMOVED_FILES+=("${relative}")
    fi
done < "${PREVIOUS_FILE_LIST}"

if [[ "${#CHANGED_FILES[@]}" -eq 0 && "${#REMOVED_FILES[@]}" -eq 0 ]]; then
    temporary_inventory="${MANAGED_INVENTORY}.tmp.$$"
    cp -- "${REMOTE_FILE_LIST}" "${temporary_inventory}"
    mv -f -- "${temporary_inventory}" "${MANAGED_INVENTORY}"
    progress "Already up to date. No source files changed."
    exit 0
fi

printf '%s\n' "${CHANGED_FILES[@]}" | sort -u > "${WORK_DIR}/changed.list"
if ((${#CHANGED_FILES[@]})); then
    mapfile -t CHANGED_FILES < "${WORK_DIR}/changed.list"
else
    : > "${WORK_DIR}/changed.list"
fi
progress "Added or changed files: ${#CHANGED_FILES[@]}"
progress "Deleted files: ${#REMOVED_FILES[@]}"

REQUIREMENTS_CHANGED=0
for relative in "${CHANGED_FILES[@]}"; do
    [[ "${relative}" == "requirements.txt" ]] && REQUIREMENTS_CHANGED=1
done

if [[ "${REQUIREMENTS_CHANGED}" -eq 1 ]]; then
    progress "requirements.txt changed; creating an isolated virtual environment..."
    VENV_NEW="${WORK_DIR}/venv"
    : > "${DEPENDENCY_LOG}"
    if ! "${PYTHON_BIN}" -m venv "${VENV_NEW}" >>"${DEPENDENCY_LOG}" 2>&1; then
        progress "DEPENDENCY_UPDATE_REQUIRED=1"
        progress "Python venv creation failed; the new source was not started."
        exit 42
    fi
    if ! "${VENV_NEW}/bin/python" -m pip install --disable-pip-version-check -r "${SOURCE_ROOT}/requirements.txt" >>"${DEPENDENCY_LOG}" 2>&1; then
        progress "DEPENDENCY_UPDATE_REQUIRED=1"
        progress "Dependency installation failed; the new source was not started."
        exit 42
    fi
    progress "All requirements installed successfully in the isolated venv."
fi

mkdir -p -- "${BACKUP_DIR}"
for relative in "${CHANGED_FILES[@]}"; do
    [[ "${relative}" == "hashforupdate" ]] && source_file="${SOURCE_ROOT}/hashforupdate" || source_file="${SOURCE_ROOT}/${relative}"
    INSTALLED_FILES+=("${relative}")
    destination="${ROOT_DIR}/${relative}"
    if [[ -f "${destination}" ]]; then
        mkdir -p -- "${BACKUP_DIR}/$(dirname -- "${relative}")"
        cp -p -- "${destination}" "${BACKUP_DIR}/${relative}"
    fi
done
for relative in "${REMOVED_FILES[@]}"; do
    destination="${ROOT_DIR}/${relative}"
    backup_path="${BACKUP_DIR}/${relative}"
    INSTALLED_FILES+=("${relative}")
    if [[ -f "${destination}" || -L "${destination}" ]]; then
        mkdir -p -- "$(dirname -- "${backup_path}")"
        cp -p -- "${destination}" "${backup_path}"
    fi
done

if [[ "${REQUIREMENTS_CHANGED}" -eq 1 ]]; then
    if [[ -d "${ROOT_DIR}/venv" ]]; then
        mkdir -p -- "${BACKUP_DIR}/venv-backup"
        mv -- "${ROOT_DIR}/venv" "${BACKUP_DIR}/venv-backup/venv"
    fi
    mv -- "${VENV_NEW}" "${ROOT_DIR}/venv"
fi

progress "Installing changed source files..."
for relative in "${CHANGED_FILES[@]}"; do
    source_file="${SOURCE_ROOT}/${relative}"
    destination="${ROOT_DIR}/${relative}"
    mkdir -p -- "$(dirname -- "${destination}")"
    if [[ "${relative}" == "shell.sh" ]]; then
        temporary_destination="$(mktemp "${destination}.XXXXXX")"
        cp -p -- "${source_file}" "${temporary_destination}"
        mv -f -- "${temporary_destination}" "${destination}"
    else
        cp -p -- "${source_file}" "${destination}"
    fi
    [[ "${relative}" != "shell.sh" ]] || chmod +x "${destination}"
done
for relative in "${REMOVED_FILES[@]}"; do
    rm -f -- "${ROOT_DIR}/${relative}"
done

progress "Restarting screen ${MAIN_SCREEN}..."
if ! restart_main; then
    progress "Main screen failed to start; restoring backup..."
    restore_backup
    restart_main || true
    die "Update rolled back. Backup: ${BACKUP_DIR}"
fi
temporary_inventory="${MANAGED_INVENTORY}.tmp.$$"
cp -- "${REMOTE_FILE_LIST}" "${temporary_inventory}"
mv -f -- "${temporary_inventory}" "${MANAGED_INVENTORY}"
progress "Update completed successfully. Backup: ${BACKUP_DIR}"
}

mode="${1:-launch}"
if (($#)); then
    shift
fi
case "$mode" in
    launch) launch_mode "$@" ;;
    restart) restart_mode "$@" ;;
    shutdown) shutdown_mode "$@" ;;
    update) update_mode "$@" ;;
    *) printf 'Usage: %s {launch|restart|shutdown|update}\n' "$0" >&2; exit 2 ;;
esac
