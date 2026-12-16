#!/bin/sh
# Idempotent installer for nwpu-campus CLI and matching AI agent skills (macOS / Linux).
# Strict rules: reuse existing uv/pipx/nwpu-campus/skills, never overwrite, never touch credentials.

set -eu

DEFAULT_SOURCE="https://github.com/Jerry2003sky/nwpu-campus/archive/refs/heads/main.zip"
DEFAULT_UV_INSTALLER="https://astral.sh/uv/install.sh"

TMP_DIR=""
CLI_BIN=""
CLI_VERSION=""
CLI_INSTALLER="existing"
SKILL_MODE="prompt"
SKILL_TARGETS=""
EXTRACTED_SKILL_DIR=""

log() {
    printf '%s\n' "$*"
}

fail() {
    printf 'Error: %s\n' "$*" >&2
    exit 1
}

cleanup() {
    if [ -n "$TMP_DIR" ] && [ -d "$TMP_DIR" ]; then
        rm -rf "$TMP_DIR"
    fi
}

ensure_tmp_dir() {
    if [ -z "$TMP_DIR" ]; then
        TMP_DIR=$(mktemp -d "${TMPDIR:-/tmp}/nwpu-campus-install.XXXXXX")
    fi
}

path_contains_dir() {
    case ":${PATH:-}:" in
        *":$1:"*) return 0 ;;
        *) return 1 ;;
    esac
}

strip_trailing_slash() {
    val="$1"
    while [ "$val" != "/" ] && [ "${val%/}" != "$val" ]; do
        val=${val%/}
    done
    printf '%s\n' "$val"
}

check_cli_binary() {
    cand="$1"
    if [ ! -x "$cand" ] || [ -d "$cand" ]; then
        fail "Found existing non-executable entry at $cand. Refusing to overwrite; please fix or remove it manually."
    fi
    if out=$("$cand" --version </dev/null 2>&1); then
        case "$out" in
            "nwpu-campus "*)
                CLI_BIN="$cand"
                CLI_VERSION="$out"
                return 0
                ;;
        esac
    fi
    fail "Found existing executable at $cand, but '--version' failed. Refusing to overwrite; please fix or remove it manually."
}

find_uv() {
    if cand=$(command -v uv 2>/dev/null); then
        if "$cand" --version </dev/null >/dev/null 2>&1; then
            printf '%s\n' "$cand"
            return 0
        fi
    fi
    xdg_data_bin=""
    if [ -n "${XDG_DATA_HOME:-}" ]; then
        xdg_data_bin="$XDG_DATA_HOME/../bin"
    fi
    cargo_bin=""
    if [ -n "${CARGO_HOME:-}" ]; then
        cargo_bin="$CARGO_HOME/bin"
    fi
    for dir in "${UV_INSTALL_DIR:-}" "${XDG_BIN_HOME:-}" "$xdg_data_bin" "$HOME/.local/bin" "$cargo_bin" "$HOME/.cargo/bin"; do
        if [ -n "$dir" ] && [ -x "$dir/uv" ] && [ ! -d "$dir/uv" ]; then
            if "$dir/uv" --version </dev/null >/dev/null 2>&1; then
                printf '%s\n' "$dir/uv"
                return 0
            fi
        fi
    done
    return 1
}

find_pipx() {
    if cand=$(command -v pipx 2>/dev/null); then
        if "$cand" --version </dev/null >/dev/null 2>&1; then
            printf '%s\n' "$cand"
            return 0
        fi
    fi
    for dir in "${PIPX_BIN_DIR:-}" "${XDG_BIN_HOME:-}" "$HOME/.local/bin"; do
        if [ -n "$dir" ] && [ -x "$dir/pipx" ] && [ ! -d "$dir/pipx" ]; then
            if "$dir/pipx" --version </dev/null >/dev/null 2>&1; then
                printf '%s\n' "$dir/pipx"
                return 0
            fi
        fi
    done
    return 1
}

find_python311() {
    for py_name in python3.13 python3.12 python3.11 python3; do
        if py_cand=$(command -v "$py_name" 2>/dev/null); then
            if py_exec=$("$py_cand" -c 'import sys; print(sys.executable); raise SystemExit(0 if sys.version_info >= (3, 11) else 1)' </dev/null 2>/dev/null); then
                printf '%s\n' "$py_exec"
                return 0
            fi
        fi
    done
    return 1
}

detect_existing_cli() {
    if cand=$(command -v nwpu-campus 2>/dev/null); then
        check_cli_binary "$cand"
        return 0
    fi
    for dir in "${UV_TOOL_BIN_DIR:-}" "${PIPX_BIN_DIR:-}" "${XDG_BIN_HOME:-}" "$HOME/.local/bin"; do
        if [ -n "$dir" ] && { [ -e "$dir/nwpu-campus" ] || [ -L "$dir/nwpu-campus" ]; }; then
            check_cli_binary "$dir/nwpu-campus"
            return 0
        fi
    done
    if uv_existing=$(find_uv); then
        if uv_bin_dir=$("$uv_existing" tool dir --bin </dev/null 2>/dev/null); then
            if [ -n "$uv_bin_dir" ] && { [ -e "$uv_bin_dir/nwpu-campus" ] || [ -L "$uv_bin_dir/nwpu-campus" ]; }; then
                check_cli_binary "$uv_bin_dir/nwpu-campus"
                return 0
            fi
        fi
    fi
    return 1
}

download_file() {
    url="$1"
    dest="$2"
    if command -v curl >/dev/null 2>&1; then
        curl -fsSL "$url" -o "$dest" </dev/null
    elif command -v wget >/dev/null 2>&1; then
        wget -qO "$dest" "$url" </dev/null
    else
        fail "Neither curl nor wget is available to download $url"
    fi
}

install_uv() {
    uv_src="${NWPU_CAMPUS_UV_INSTALLER:-$DEFAULT_UV_INSTALLER}"
    ensure_tmp_dir
    if [ -f "$uv_src" ]; then
        uv_script="$uv_src"
    else
        uv_script="$TMP_DIR/uv-install.sh"
        log "Installing uv (official installer may update your shell profile for PATH)..."
        download_file "$uv_src" "$uv_script"
    fi
    sh "$uv_script" </dev/null
    if ! find_uv >/dev/null 2>&1; then
        fail "uv installation finished, but the uv executable could not be found."
    fi
}

install_with_uv() {
    uv_bin="$1"
    src="$2"
    CLI_INSTALLER="uv"
    "$uv_bin" tool install "$src" </dev/null || fail "uv tool install failed."
    uv_bin_dir=$("$uv_bin" tool dir --bin </dev/null 2>/dev/null || true)
    if [ -n "$uv_bin_dir" ] && { [ -e "$uv_bin_dir/nwpu-campus" ] || [ -L "$uv_bin_dir/nwpu-campus" ]; }; then
        check_cli_binary "$uv_bin_dir/nwpu-campus"
        return 0
    fi
    return 1
}

install_cli() {
    src="$1"
    if detect_existing_cli; then
        CLI_INSTALLER="existing"
        log "CLI already installed: $CLI_VERSION ($CLI_BIN); skipping CLI install."
        return 0
    fi

    if uv_bin=$(find_uv); then
        log "Reusing existing uv: $uv_bin"
        if install_with_uv "$uv_bin" "$src"; then
            return 0
        fi
    elif pipx_bin=$(find_pipx); then
        if py_bin=$(find_python311); then
            CLI_INSTALLER="pipx"
            log "Reusing existing pipx ($pipx_bin) with Python ($py_bin)"
            "$pipx_bin" install --python "$py_bin" "$src" </dev/null || fail "pipx install failed."
        else
            log "Found pipx, but no Python 3.11+ was detected; installing uv to provide Python 3.11+."
            install_uv
            uv_bin=$(find_uv)
            if install_with_uv "$uv_bin" "$src"; then
                return 0
            fi
        fi
    else
        install_uv
        uv_bin=$(find_uv)
        if install_with_uv "$uv_bin" "$src"; then
            return 0
        fi
    fi

    if ! detect_existing_cli; then
        fail "nwpu-campus installation completed, but the executable could not be located."
    fi
}

canonical_skill_dir() {
    printf '%s\n' "$HOME/.agents/skills/nwpu-campus"
}

is_valid_skill_dir() {
    [ -d "$1" ] && [ -f "$1/SKILL.md" ] && [ -f "$1/references/output-style.md" ]
}

skill_dest_for() {
    case "$1" in
        claude-code) printf '%s\n' "$HOME/.claude/skills/nwpu-campus" ;;
        codex) canonical_skill_dir ;;
        cursor) printf '%s\n' "$HOME/.cursor/skills/nwpu-campus" ;;
        *) return 1 ;;
    esac
}

add_skill_target() {
    case " $SKILL_TARGETS " in
        *" $1 "*) ;;
        *) SKILL_TARGETS="$SKILL_TARGETS $1" ;;
    esac
}

can_prompt_tty() {
    if [ -n "${CI:-}" ] || [ -n "${NWPU_CAMPUS_NONINTERACTIVE:-}" ]; then
        return 1
    fi
    if [ ! -t 1 ]; then
        return 1
    fi
    (exec </dev/tty) 2>/dev/null
}

prompt_skill_selection() {
    mark_claude=""
    mark_codex=""
    mark_cursor=""
    if [ -d "$HOME/.claude" ]; then mark_claude=" [detected]"; fi
    if [ -d "$HOME/.codex" ] || [ -d "$HOME/.agents" ]; then mark_codex=" [detected]"; fi
    if [ -d "$HOME/.cursor" ]; then mark_cursor=" [detected]"; fi

    log ""
    log "Select AI clients to install the nwpu-campus skill"
    log "(stored once in ~/.agents/skills/nwpu-campus and symlinked to other clients):"
    log "  1) claude-code$mark_claude"
    log "  2) codex$mark_codex"
    log "  3) cursor$mark_cursor"
    log "  0) Skip skill install (CLI only)"

    while :; do
        printf 'Enter numbers separated by commas or spaces (e.g. 1,3) [default: 0]: ' >/dev/tty
        if ! IFS= read -r reply </dev/tty; then
            SKILL_MODE="none"
            SKILL_TARGETS=""
            return 0
        fi
        normalized=$(printf '%s' "$reply" | tr ' \t' ',,' | tr -s ',')
        normalized=${normalized#,}
        normalized=${normalized%,}
        if [ -z "$normalized" ] || [ "$normalized" = "0" ]; then
            SKILL_MODE="none"
            SKILL_TARGETS=""
            return 0
        fi

        SKILL_MODE="explicit"
        SKILL_TARGETS=""
        invalid_item=""
        rest="$normalized"
        while [ -n "$rest" ]; do
            case "$rest" in
                *,*)
                    item=${rest%%,*}
                    rest=${rest#*,}
                    ;;
                *)
                    item="$rest"
                    rest=""
                    ;;
            esac
            case "$item" in
                "") ;;
                0)
                    SKILL_MODE="none"
                    SKILL_TARGETS=""
                    return 0
                    ;;
                1) add_skill_target "claude-code" ;;
                2) add_skill_target "codex" ;;
                3) add_skill_target "cursor" ;;
                *)
                    invalid_item="$item"
                    break
                    ;;
            esac
        done
        if [ -z "$invalid_item" ] && [ -n "$SKILL_TARGETS" ]; then
            return 0
        fi
        printf 'Invalid selection "%s". Please enter numbers 1, 2, 3, or 0.\n' "$invalid_item" >/dev/tty
    done
}

validate_skill_config() {
    raw=$(printf '%s' "${NWPU_CAMPUS_SKILL:-}" | tr -d '[:space:]' | tr '[:upper:]' '[:lower:]')
    if [ -z "$raw" ]; then
        SKILL_MODE="prompt"
        SKILL_TARGETS=""
        return 0
    fi
    if [ "$raw" = "none" ]; then
        SKILL_MODE="none"
        SKILL_TARGETS=""
        return 0
    fi

    SKILL_MODE="explicit"
    SKILL_TARGETS=""
    rest="$raw"
    while [ -n "$rest" ]; do
        case "$rest" in
            *,*)
                token=${rest%%,*}
                rest=${rest#*,}
                ;;
            *)
                token="$rest"
                rest=""
                ;;
        esac
        if [ -z "$token" ]; then
            continue
        fi
        case "$token" in
            claude-code|codex|cursor) add_skill_target "$token" ;;
            *)
                printf 'Error: invalid NWPU_CAMPUS_SKILL value "%s". Expected none or a comma-separated list of: claude-code, codex, cursor.\n' "$token" >&2
                exit 2
                ;;
        esac
    done
    if [ -z "$SKILL_TARGETS" ]; then
        printf 'Error: NWPU_CAMPUS_SKILL did not contain a valid client name. Expected none or: claude-code, codex, cursor.\n' >&2
        exit 2
    fi
}

extract_skill_source() {
    src="$1"
    ensure_tmp_dir
    if [ -f "$src" ]; then
        zip_path="$src"
    else
        zip_path="$TMP_DIR/nwpu-campus.zip"
        log "Downloading archive for skill files..."
        download_file "$src" "$zip_path"
    fi

    extract_dir="$TMP_DIR/extract"
    mkdir -p "$extract_dir"
    if command -v unzip >/dev/null 2>&1; then
        unzip -q "$zip_path" -d "$extract_dir" </dev/null
    elif py_cmd=$(command -v python3 2>/dev/null); then
        "$py_cmd" -m zipfile -e "$zip_path" "$extract_dir" </dev/null
    else
        fail "Neither unzip nor python3 is available to extract skill files."
    fi

    if [ -f "$extract_dir/skills/nwpu-campus/SKILL.md" ]; then
        EXTRACTED_SKILL_DIR="$extract_dir/skills/nwpu-campus"
        return 0
    fi
    for match in "$extract_dir"/*/skills/nwpu-campus; do
        if [ -f "$match/SKILL.md" ]; then
            EXTRACTED_SKILL_DIR="$match"
            return 0
        fi
    done
    fail "Could not locate skills/nwpu-campus/SKILL.md inside $src."
}

ensure_canonical_skill() {
    src="$1"
    canon=$(canonical_skill_dir)
    if [ -e "$canon" ] || [ -L "$canon" ]; then
        if is_valid_skill_dir "$canon"; then
            log "Canonical skill already present at $canon; reusing."
            return 0
        fi
        fail "Found incomplete or broken skill entry at $canon. Refusing to overwrite; please remove it manually."
    fi

    extract_skill_source "$src"
    parent=$(dirname "$canon")
    mkdir -p "$parent"
    stage="$parent/.nwpu-campus.tmp.$$"
    rm -rf "$stage"
    cp -R "$EXTRACTED_SKILL_DIR" "$stage"
    if ! is_valid_skill_dir "$stage"; then
        rm -rf "$stage"
        fail "Extracted skill directory is incomplete."
    fi
    mv "$stage" "$canon"
    log "Installed skill files to $canon"
}

install_skills() {
    src="$1"
    if [ "$SKILL_MODE" = "prompt" ]; then
        if can_prompt_tty; then
            prompt_skill_selection
        else
            log "Non-interactive session with NWPU_CAMPUS_SKILL unset; skipping skill install."
            log "To install the skill, set NWPU_CAMPUS_SKILL=claude-code (or codex/cursor, comma-separated) and re-run."
            return 0
        fi
    fi

    if [ "$SKILL_MODE" = "none" ] || [ -z "$SKILL_TARGETS" ]; then
        log "Skipping skill install (CLI only)."
        return 0
    fi

    canon=$(strip_trailing_slash "$(canonical_skill_dir)")
    need_canonical="0"
    missing_links=""

    for agent in claude-code codex cursor; do
        case " $SKILL_TARGETS " in
            *" $agent "*)
                dest=$(strip_trailing_slash "$(skill_dest_for "$agent")")
                if [ "$dest" = "$canon" ]; then
                    if [ -e "$canon" ] || [ -L "$canon" ]; then
                        if is_valid_skill_dir "$canon"; then
                            log "Skill ($agent) already present at $canon; skipping."
                        else
                            fail "Found incomplete or broken skill entry at $canon. Refusing to overwrite; please remove it manually."
                        fi
                    else
                        need_canonical="1"
                    fi
                elif [ -L "$dest" ]; then
                    if [ -e "$dest" ]; then
                        if is_valid_skill_dir "$dest"; then
                            log "Skill ($agent) already present at $dest; skipping."
                        else
                            fail "Found existing symlink at $dest pointing to an invalid skill directory. Refusing to overwrite; please remove it manually."
                        fi
                    else
                        link_target=$(readlink "$dest" 2>/dev/null || true)
                        link_target=$(strip_trailing_slash "$link_target")
                        if [ "$link_target" = "$canon" ]; then
                            log "Detected dangling link at $dest -> $canon; restoring canonical skill."
                            need_canonical="1"
                        else
                            fail "Found broken symlink at $dest -> $link_target. Refusing to overwrite; please remove it manually."
                        fi
                    fi
                elif [ -e "$dest" ]; then
                    if is_valid_skill_dir "$dest"; then
                        log "Skill ($agent) already present at $dest; skipping."
                    else
                        fail "Found existing non-skill entry at $dest. Refusing to overwrite; please remove it manually."
                    fi
                else
                    need_canonical="1"
                    missing_links="$missing_links $agent"
                fi
                ;;
        esac
    done

    if [ "$need_canonical" = "0" ]; then
        return 0
    fi

    ensure_canonical_skill "$src"

    for agent in claude-code cursor; do
        case " $missing_links " in
            *" $agent "*)
                dest=$(strip_trailing_slash "$(skill_dest_for "$agent")")
                if [ -e "$dest" ] || [ -L "$dest" ]; then
                    if is_valid_skill_dir "$dest"; then
                        log "Skill ($agent) already available at $dest; skipping link."
                        continue
                    fi
                    fail "Found unexpected entry at $dest before linking. Refusing to overwrite."
                fi
                mkdir -p "$(dirname "$dest")"
                ln -s "$canon" "$dest"
                log "Linked skill ($agent): $dest -> $canon"
                ;;
        esac
    done
}

main() {
    trap cleanup EXIT
    trap 'exit 130' INT
    trap 'exit 143' TERM

    os_name=$(uname -s 2>/dev/null || printf 'unknown')
    case "$os_name" in
        Darwin|Linux) ;;
        *)
            fail "Unsupported OS '$os_name'. On Windows, please run the PowerShell installer instead."
            ;;
    esac

    validate_skill_config

    source_spec="${NWPU_CAMPUS_SOURCE:-$DEFAULT_SOURCE}"
    install_cli "$source_spec"
    if [ -z "$CLI_BIN" ]; then
        fail "nwpu-campus CLI verification failed."
    fi
    install_skills "$source_spec"

    log ""
    log "Verified CLI: $CLI_VERSION ($CLI_BIN)"
    cli_dir=$(dirname "$CLI_BIN")
    if ! path_contains_dir "$cli_dir"; then
        case "$CLI_INSTALLER" in
            uv)
                log "Note: $cli_dir is not in your current PATH. Open a new terminal or run 'uv tool update-shell'."
                ;;
            pipx)
                log "Note: $cli_dir is not in your current PATH. Open a new terminal or run 'pipx ensurepath'."
                ;;
            *)
                log "Note: $cli_dir is not in your current PATH. Add it to PATH or open a new terminal."
                ;;
        esac
    fi
    log "Next step: run 'nwpu-campus auth login' in your terminal to sign in, then start a new AI chat."
}

main "$@"
