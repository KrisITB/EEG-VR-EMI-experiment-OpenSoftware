#!/usr/bin/env bash
# Start script for Ubuntu/Linux/macOS
#
#   ./start.sh                     the real server (default)
#   ./start.sh --main-test-mode    Main test mode: real Main, run in the separate folder
#                                  main_test_root/ (seeded once by COPYING only the Main admission records),
#                                  every page and record labelled
#                                  "MAIN TEST MODE: technical validation, not study data".
#                                  The real study state is never read or changed (pm248): the
#                                  test folder has its own. To make a TEST freeze inside it:
#                                  ./start.sh --main-test-mode --allow-freeze, then press Freeze.
#                                  See docs/operator/main-test-mode.md.
#   ./start.sh --tv-mode           technical-validation mode: TV campaigns can be started,
#                                  resumed and analysed (off by default: Preparation only).
#   ./start.sh --allow-freeze      the preregistration freeze can be pressed (off by default).

set -euo pipefail

MAIN_TEST_MODE=0
TV_MODE=0
ALLOW_FREEZE=0
for arg in "$@"; do
    case "$arg" in
        --main-test-mode) MAIN_TEST_MODE=1 ;;
        --tv-mode) TV_MODE=1 ;;
        --allow-freeze) ALLOW_FREEZE=1 ;;
        *)
            echo "Unknown option: $arg (the options are --main-test-mode, --tv-mode and --allow-freeze)" >&2
            exit 2
            ;;
    esac
done
# The switches are chosen here, on the command line, and nowhere else: without the
# option the variable is set to 0, so an inherited environment cannot switch it on.
export EEG_MAIN_TEST_MODE="$MAIN_TEST_MODE"
export EEG_TV_MODE="$TV_MODE"
export EEG_ALLOW_FREEZE="$ALLOW_FREEZE"

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" >/dev/null 2>&1 && pwd)"
cd "$SCRIPT_DIR"

EEG_HOST="${EEG_HOST:-0.0.0.0}"
EEG_PORT="${EEG_PORT:-8000}"
# File watching (uvicorn --reload) is OFF by default: a restart mid-Run loses in-memory device state.
# Dev opt-in only: EEG_RELOAD=1 (also true/yes/on). Never use it during a Run or sitting.
EEG_RELOAD="${EEG_RELOAD:-0}"
EEG_BACKEND_WORKERS="1"
export EEG_HOST EEG_PORT EEG_RELOAD EEG_BACKEND_WORKERS

detect_lan_ip() {
    local ip_addr=""

    if command -v ip >/dev/null 2>&1; then
        ip_addr="$(ip route get 1.1.1.1 2>/dev/null | awk '{for (i=1; i<=NF; i++) if ($i=="src") {print $(i+1); exit}}' || true)"
    fi

    if [[ -z "$ip_addr" ]] && command -v hostname >/dev/null 2>&1; then
        ip_addr="$(hostname -I 2>/dev/null | awk '{print $1}' || true)"
    fi

    if [[ -z "$ip_addr" ]] && command -v ipconfig >/dev/null 2>&1; then
        ip_addr="$(ipconfig getifaddr en0 2>/dev/null || true)"
    fi

    printf '%s' "$ip_addr"
}

add_to_path_for_process() {
    case ":$PATH:" in
        *":$1:"*) ;;
        *) export PATH="$1:$PATH" ;;
    esac
}

ensure_adb() {
    case "${EEG_SKIP_ADB_INSTALL:-}" in
        1|true|TRUE|yes|YES)
            echo "Skipping ADB auto-install because EEG_SKIP_ADB_INSTALL is set."
            return
            ;;
    esac

    if command -v adb >/dev/null 2>&1; then
        echo "ADB:          $(command -v adb)"
        return
    fi

    platform_tools_root="${SCRIPT_DIR}/.eeg-live/android-platform-tools"
    platform_tools_dir="${platform_tools_root}/platform-tools"
    adb_path="${platform_tools_dir}/adb"

    if [[ -x "$adb_path" ]]; then
        add_to_path_for_process "$platform_tools_dir"
        echo "ADB:          $adb_path"
        return
    fi

    os_name="$(uname -s)"
    case "$os_name" in
        Darwin) archive_name="platform-tools-latest-darwin.zip" ;;
        Linux) archive_name="platform-tools-latest-linux.zip" ;;
        *)
            echo "ADB auto-install skipped: unsupported OS '$os_name'."
            return
            ;;
    esac

    if ! command -v unzip >/dev/null 2>&1; then
        echo "ADB auto-install skipped: unzip is not installed."
        return
    fi

    download_url="https://dl.google.com/android/repository/${archive_name}"
    zip_path="${platform_tools_root}/${archive_name}"
    extract_root="${platform_tools_root}/extract"

    echo "ADB not found. Downloading Android SDK Platform Tools..."
    mkdir -p "$platform_tools_root"
    rm -rf "$extract_root"

    if command -v curl >/dev/null 2>&1; then
        download_cmd=(curl -fL "$download_url" -o "$zip_path")
    elif command -v wget >/dev/null 2>&1; then
        download_cmd=(wget -O "$zip_path" "$download_url")
    else
        echo "ADB auto-install skipped: curl or wget is required to download Platform Tools."
        return
    fi

    if ! "${download_cmd[@]}"; then
        echo "ADB auto-install failed: could not download Android SDK Platform Tools."
        return
    fi

    mkdir -p "$extract_root"
    if ! unzip -q "$zip_path" -d "$extract_root"; then
        echo "ADB auto-install failed: could not extract Platform Tools."
        return
    fi

    extracted_platform_tools="${extract_root}/platform-tools"
    if [[ ! -x "${extracted_platform_tools}/adb" ]]; then
        echo "ADB auto-install failed: downloaded archive did not contain adb."
        return
    fi

    rm -rf "$platform_tools_dir"
    mv "$extracted_platform_tools" "$platform_tools_dir"
    rm -rf "$extract_root" "$zip_path"
    chmod +x "$adb_path" || true

    add_to_path_for_process "$platform_tools_dir"
    echo "ADB installed: $adb_path"
}

expected_python_version() {
    local authority_file="${SCRIPT_DIR}/.python-version"
    if [[ ! -f "$authority_file" ]]; then
        echo "Python version authority is missing: ${authority_file}"
        exit 1
    fi
    local expected
    expected="$(tr -d '[:space:]' < "$authority_file")"
    if [[ -z "$expected" ]]; then
        echo "Python version authority is empty: ${authority_file}"
        exit 1
    fi
    printf '%s' "$expected"
}

python_identity() {
    "$1" -c 'import platform; print(platform.python_implementation() + " " + platform.python_version())' 2>/dev/null
}

resolve_exact_bootstrap_python() {
    local expected="$1"
    local -a candidates=()
    local candidate=""
    local identity=""

    if [[ -n "${PYTHON:-}" ]]; then
        candidates+=("$PYTHON")
    fi
    candidates+=(python3.13 python3 python)

    for candidate in "${candidates[@]}"; do
        if ! command -v "$candidate" >/dev/null 2>&1 && [[ ! -x "$candidate" ]]; then
            continue
        fi
        identity="$(python_identity "$candidate" || true)"
        if [[ "$identity" == "CPython ${expected}" ]]; then
            printf '%s' "$candidate"
            return
        fi
    done

    echo "No exact CPython ${expected} bootstrap interpreter was found." >&2
    echo "Set PYTHON to an independently verified CPython ${expected} executable." >&2
    return 1
}

verify_runtime() {
    if ! "$PYTHON" -m eeg.runtime_environment --root "$SCRIPT_DIR"; then
        echo "The selected runtime failed the locked Experiment 1 dependency contract." >&2
        echo "Existing environments are never repaired automatically; rebuild separately from requirements.lock.txt." >&2
        exit 1
    fi
}

select_existing_project_venv() {
    if [[ -x ".venv/bin/python" ]]; then
        PYTHON=".venv/bin/python"
        return 0
    fi
    if [[ -e ".venv" ]]; then
        echo "Existing .venv is incomplete: .venv/bin/python is not executable." >&2
        echo "Refusing to modify or normalize the existing environment." >&2
        exit 1
    fi
    return 1
}

create_clean_project_venv() {
    local expected="$1"
    local bootstrap_python=""
    local tooling_lock="${SCRIPT_DIR}/requirements-tooling.lock.txt"
    local runtime_lock="${SCRIPT_DIR}/requirements.lock.txt"

    case "${EEG_SKIP_PY_DEPS_INSTALL:-}" in
        1|true|TRUE|yes|YES)
            echo "Cannot create .venv while EEG_SKIP_PY_DEPS_INSTALL is set." >&2
            echo "Create it separately from the hashed locks or unset the variable." >&2
            exit 1
            ;;
    esac
    for lock in "$tooling_lock" "$runtime_lock"; do
        if [[ ! -f "$lock" ]]; then
            echo "Required hashed lock is missing: ${lock}" >&2
            exit 1
        fi
    done

    bootstrap_python="$(resolve_exact_bootstrap_python "$expected")" || exit 1
    echo "Creating Python ${expected} virtual environment from verified ${bootstrap_python}: .venv"
    "$bootstrap_python" -m venv ".venv"
    PYTHON=".venv/bin/python"
    if [[ "$(python_identity "$PYTHON" || true)" != "CPython ${expected}" ]]; then
        echo "New .venv did not preserve exact CPython ${expected}; refusing startup." >&2
        exit 1
    fi
    "$PYTHON" -m pip install --require-hashes -r "$tooling_lock"
    "$PYTHON" -m pip install --require-hashes -r "$runtime_lock"
}

EXPECTED_PYTHON="$(expected_python_version)"
if select_existing_project_venv; then
    if [[ "$(python_identity "$PYTHON" || true)" != "CPython ${EXPECTED_PYTHON}" ]]; then
        echo "Existing .venv has the wrong Python identity; required CPython ${EXPECTED_PYTHON}." >&2
        echo "Refusing to modify or replace the existing environment." >&2
        exit 1
    fi
else
    create_clean_project_venv "$EXPECTED_PYTHON"
fi

verify_runtime

case "${EEG_RUNTIME_VALIDATE_ONLY:-}" in
    1|true|TRUE|yes|YES)
        echo "Runtime validation passed; EEG_RUNTIME_VALIDATE_ONLY requested no server or device setup."
        exit 0
        ;;
esac

if ! "$PYTHON" -m uvicorn --version >/dev/null 2>&1; then
    echo "uvicorn is not available for the verified runtime: $PYTHON"
    exit 1
fi

ensure_adb

uvicorn_args=(-m uvicorn main:app --host "$EEG_HOST" --port "$EEG_PORT" --workers 1)

if [[ "$MAIN_TEST_MODE" == "1" ]]; then
    case "$(printf '%s' "$EEG_RELOAD" | tr '[:upper:]' '[:lower:]')" in
        1|true|yes|on)
            echo "Main test mode never runs with file watching (EEG_RELOAD); unset it." >&2
            exit 1
            ;;
    esac
    PYTHON="$(cd "$(dirname "$PYTHON")" && pwd)/$(basename "$PYTHON")"
    MAIN_TEST_ROOT_DIR="$("$PYTHON" -m eeg.main_test_mode where)"
    if [[ ! -f "$MAIN_TEST_ROOT_DIR/.main_test_root.json" ]]; then
        if [[ -e "$MAIN_TEST_ROOT_DIR" ]]; then
            echo "$MAIN_TEST_ROOT_DIR exists but is not a Main test root; refusing." >&2
            exit 1
        fi
        echo "Seeding the Main test root: COPYING the Main admission records (no recordings) into $MAIN_TEST_ROOT_DIR; the real ones are only read..."
        "$PYTHON" -m eeg.main_test_mode seed
    fi
    # Rotated logs go inside the test root, never ~/archive; SD/CMS folders follow the test root.
    export EEGVR_LOG_ARCHIVE_DIR="$MAIN_TEST_ROOT_DIR/archive/logs"
    unset EEG_EMULATED_SD_DIR EEG_CMS_DIR
    cd "$MAIN_TEST_ROOT_DIR"
    uvicorn_args+=(--app-dir "$SCRIPT_DIR")
    echo "MAIN TEST MODE: technical validation, not study data"
    echo "Test root:    $MAIN_TEST_ROOT_DIR (all writes go here; the checks read the copied records here, the quality-limits sample included; the real data/ and .w/ are not opened)"
    echo "Clean up:     bash tools/data_cleanup/cleanup_main_test_root.sh (stop the server first)"
fi
reload_flag="$(printf '%s' "$EEG_RELOAD" | tr '[:upper:]' '[:lower:]')"
reload_enabled=0
case "$reload_flag" in
    1|true|yes|on)
        reload_enabled=1
        uvicorn_args+=(--reload)
        reload_excludes=(
            "data/*"
            ".eeg-live/*"
            "tmp/*"
            ".tmp_pytest/*"
            ".pytest_cache/*"
            ".matplotlib-cache/*"
            ".venv/*"
            "__pycache__/*"
            "*.pyc"
            "logs/*"
            "logs/**"
            "*.log"
        )
        for pattern in "${reload_excludes[@]}"; do
            uvicorn_args+=(--reload-exclude "$pattern")
        done
        ;;
    *) ;;
esac

echo "Starting EEG-VR EMI Server..."
if [[ "$reload_enabled" == "1" ]]; then
    echo "File watching: ON (dev mode, EEG_RELOAD=1, never use during a Run)"
else
    echo "File watching: OFF (live mode)"
fi
echo "Project root: $SCRIPT_DIR"
echo "Local access: http://localhost:${EEG_PORT}"
case "$EEG_HOST" in
    0.0.0.0|::)
        lan_host="$(detect_lan_ip)"
        if [[ -n "$lan_host" ]]; then
            echo "LAN access:   http://${lan_host}:${EEG_PORT}"
            echo "Remote use:   open that LAN URL on a trusted machine; Run, Diagnostic, and both Flightdecks use it."
        else
            echo "LAN access:   no non-loopback IPv4 address was detected."
        fi
        ;;
    127.0.0.1|localhost|::1)
        echo "Bound address: ${EEG_HOST}"
        echo "LAN access:   disabled by EEG_HOST."
        ;;
    *)
        echo "Bound address: ${EEG_HOST}"
        echo "LAN access:   http://${EEG_HOST}:${EEG_PORT}"
        ;;
esac
if [[ -n "${VR_LAUNCH_BASE_URL:-}" ]]; then
    echo "VR Wi-Fi URL: ${VR_LAUNCH_BASE_URL} (explicit override)"
else
    echo "VR Wi-Fi URL: follows the operator page origin dynamically"
fi
echo "VR USB URL:   http://127.0.0.1:${EEG_PORT} (ADB reverse; experiment runs)"
echo "Security:     use only on a trusted LAN; this operator UI controls attached experiment hardware."

exec "$PYTHON" "${uvicorn_args[@]}"
