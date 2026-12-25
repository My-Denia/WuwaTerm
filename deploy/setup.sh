#!/bin/sh
# Official one-command install and opt-in enablement for this checkout.
#
#   ./deploy/setup.sh                      Core API only (shared translation service)
#   ./deploy/setup.sh --with-web --web-origin https://...
#                                          Core API + WuwaTerm-Web workbench
#   ./deploy/setup.sh --with-windows       Core API + Windows desktop token & pairing info
#   ./deploy/setup.sh --with-telegram      Core API + standalone WuwaTerm-Telegram (HTTP mode)
#   ./deploy/setup.sh --with-all --web-origin https://...
#                                          Core API + Web + Telegram + Windows
#   ./deploy/setup.sh --status | --check   report what is installed and healthy
#
# Re-running the same command is the supported way to add a surface to an
# existing installation: the .env, the credential store, the Web/Telegram
# secrets and the Compose services are only created when they are missing, and
# a database is rebuilt only when it does not match this release. Nothing here
# prints a secret; the operator receives file paths instead.
#
# Core (wuwaterm-api + data/terms.db) is the single shared base. Web, Windows
# and Telegram each receive an independent device token and state directory
# (state-api/, state-web/, state-telegram/) and consume Core over HTTP /v1.
#
# Requirements: Linux with Docker (Compose v2), curl, and a POSIX shell. The
# source checkout stays necessary because the Compose files, entrypoints and
# data commands live in it; the images themselves come from GHCR unless
# --build-local is passed.
set -eu
umask 077

code_root=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd -P)
cd "$code_root"

with_telegram=0
telegram_package=
with_web=0
web_prefix=
web_prefix_set=0
web_package=
web_package_backup=
web_download_dir=
swa_staging=
web_origin=
with_windows=0
build_local=0
image_tag=${WUWATERM_IMAGE_TAG:-}
mode=install
check_strict=0
non_interactive=0
llm_skipped=0
api_image_ready=0

usage() {
    cat <<'EOF'
Usage: ./deploy/setup.sh [options]

Start the shared Core translation service (wuwaterm-api + data/terms.db), and
add any combination of client surfaces.

  (no flag)             Core HTTP API only: dictionary lookup, translation,
                        review, device credentials. No bot is started, so an
                        API-only installation cannot fall into a bot restart
                        loop.
  --with-web            Also install and start the WuwaTerm-Web workbench.
                        Requires a published Web package: either the official
                        GitHub release assets (manifest-{root|prefix}.json and
                        SHA256SUMS-{root|prefix}) or --web-package.
  --web-prefix PATH     URL prefix of the Web build (for example /private).
                        Defaults to the value already stored in
                        state-web/web.env, otherwise empty (the root path,
                        needing the root-path package). Pass --web-prefix / or
                        --web-prefix "" to return a prefixed install to the
                        root path; a different value updates
                        state-web/web.env and needs the matching package.
  --web-package PATH    Use a local Web package instead of a release: a
                        directory holding bundle/start.mjs (with or without a
                        manifest), or a .tar.gz/.tgz archive.
  --web-origin URL      External HTTPS origin the Web workbench is served
                        from, without the prefix (for example
                        https://wuwaterm.example). The reverse proxy keeps
                        terminating TLS; the Web process uses this origin for
                        its session cookies. Defaults to WUWATERM_WEB_ORIGIN,
                        then the value already stored in state-web/web.env;
                        a different value updates that file, keeping its
                        existing credentials and other settings.
  --with-windows        Also issue a dedicated Windows desktop device token
                        (state-api/windows-device.token, mode 0600) and print
                        the verified WuwaTerm-Windows release download, SHA-256
                        and HTTPS reverse-proxy pairing instructions from
                        contracts/products.json.
  --with-telegram       Also orchestrate standalone WuwaTerm-Telegram in HTTP
                        mode against Core (requires >= v0.7.0
                        or an explicit compatible --telegram-package; older
                        releases such as v0.6.1 have no HTTP backend and fail
                        closed): issues a dedicated telegram
                        device token (state-telegram/device.token, mode 0600),
                        writes state-telegram/telegram.env (mode 0600) with
                        WUWATERM_CORE_MODE=http, WUWATERM_CORE_API_URL and
                        WUWATERM_CORE_API_TOKEN, verifies image.oci.tar against
                        SHA256SUMS, mounts state-telegram/state/ read-write,
                        and starts/health-checks wuwaterm-telegram labeled
                        org.wuwaterm.managed-by=setup.sh. Requires
                        TELEGRAM_BOT_TOKEN in .env (or already in
                        state-telegram/telegram.env).
  --telegram-package PATH
                        Use a local WuwaTerm-Telegram OCI archive (image.oci.tar
                        or a directory containing image.oci.tar and optional
                        SHA256SUMS) instead of downloading the release asset.
                        Implies --with-telegram.
  --with-all            Idempotent combination of Core + Web + Telegram +
                        Windows (equivalent to --with-web --with-telegram
                        --with-windows). Each client gets its own device token
                        and state directory while sharing wuwaterm-api and
                        data/terms.db.
  --non-interactive     Never prompt for missing values: an empty required
                        .env setting fails closed at once. This is also the
                        behaviour whenever stdin is not a terminal.
  --build-local         Build the runtime images from this checkout instead of
                        pulling the official images.
  --image-tag TAG       Official image tag to pull. Default: v<declared version>.
  --status              Report the installed components, data version and
                        health without changing anything.
  --check               Like --status, but exit non-zero when the API is not
                        ready.
  -h, --help            Show this help.

Environment: WUWATERM_IMAGE_TAG is honoured; WUWATERM_WEB_NODE_IMAGE overrides
the Node image used to run a Web package (default node:24-alpine).
WUWATERM_API_KNOWLEDGE_DB_PATH enables a companion read-only entity knowledge
database bound to data/terms.db's revision. It is on by default: when the
variable is unset, setup.sh uses data/knowledge.db, verifies an existing file
against data/terms.db or builds, verifies, and atomically installs it. Set it
to off, none or disabled (or leave it explicitly empty) to keep the previous
single-database behaviour an existing .env may already have chosen. Missing or
revision-mismatched knowledge.db at API runtime degrades safely to
dictionary-only mode without blocking wuwaterm-api startup.
WUWATERM_TELEGRAM_VERSION selects the WuwaTerm-Telegram release tag to install
(use a published tag, not latest).
WUWATERM_WEB_VERSION picks the WuwaTerm-Web release the Web install downloads:
a tag (vX.Y.Z or web-vX.Y.Z) or latest. Releases up to 0.17.x are v* tags in
My-Denia/WuwaTerm-Web; 0.18.0 and later are web-v* tags in this repository.
latest resolves the newest stable web-v* release through the GitHub releases
API at download time.
WUWATERM_WINDOWS_VERSION selects the Windows tag for pairing instructions.
All three default to the release tags in this checkout's contracts/products.json
or the script's own constants if the file or Python 3 is unavailable.
EOF
}

fail() {
    printf 'setup: %s\n' "$1" >&2
    exit 1
}

usage_error() {
    printf 'setup: %s\n\n' "$1" >&2
    usage >&2
    exit 2
}

need_value() {
    [ "$#" -ge 2 ] || usage_error "option $1 needs a value"
}

while [ "$#" -gt 0 ]; do
    case "$1" in
        --with-telegram) with_telegram=1 ;;
        --with-legacy-bot)
            usage_error "--with-legacy-bot has been removed: the legacy inline bot has been retired from Core; use --with-telegram (or roll back to v0.16.0)" ;;
        --telegram-dir|--telegram-dir=*)
            usage_error "--telegram-dir has been removed: --with-telegram now orchestrates standalone WuwaTerm-Telegram, or install it from its own repository" ;;
        --telegram-package)
            need_value "$@"; telegram_package=$2; shift ;;
        --telegram-package=*) telegram_package=${1#--telegram-package=} ;;
        --with-web) with_web=1 ;;
        --web-prefix)
            need_value "$@"; web_prefix=$2; web_prefix_set=1; shift ;;
        --web-prefix=*) web_prefix=${1#--web-prefix=}; web_prefix_set=1 ;;
        --web-package)
            need_value "$@"; web_package=$2; shift ;;
        --web-package=*) web_package=${1#--web-package=} ;;
        --web-origin)
            need_value "$@"; web_origin=$2; shift ;;
        --web-origin=*) web_origin=${1#--web-origin=} ;;
        --with-windows) with_windows=1 ;;
        --with-all)
            with_web=1
            with_telegram=1
            with_windows=1 ;;
        --non-interactive) non_interactive=1 ;;
        --build-local) build_local=1 ;;
        --image-tag)
            need_value "$@"; image_tag=$2; shift ;;
        --image-tag=*) image_tag=${1#--image-tag=} ;;
        --status) mode=status ;;
        --check) mode=status; check_strict=1 ;;
        -h|--help|help) usage; exit 0 ;;
        *) usage_error "unknown option: $1" ;;
    esac
    shift
done

case "$web_prefix" in
    "") ;;
    /*) web_prefix=${web_prefix%/} ;;
    *) usage_error "--web-prefix must start with /" ;;
esac
# Asking for a Web package or a prefix flag is asking for the Web surface.
if [ -n "$web_package" ] || [ "$web_prefix_set" = 1 ] || [ -n "$web_prefix" ]; then
    with_web=1
fi
# Passing a local OCI package asks for Telegram.
if [ -n "$telegram_package" ]; then
    with_telegram=1
fi

# The Compose files bind-mount ../data, ../state, ../state-api, so the root is
# always the directory above deploy/. --env-file makes the root .env the single
# interpolation source regardless of the caller's working directory.
compose_file="$code_root/deploy/docker-compose.yml"
ghcr_file="$code_root/deploy/docker-compose.ghcr.yml"

compose() {
    if [ "$build_local" = 1 ] || [ -z "$image_tag" ]; then
        env WUWATERM_IMAGE_TAG="$image_tag" docker compose \
            --env-file "$code_root/.env" -f "$compose_file" "$@"
    else
        env WUWATERM_IMAGE_TAG="$image_tag" docker compose \
            --env-file "$code_root/.env" -f "$compose_file" -f "$ghcr_file" "$@"
    fi
}

declared_version() {
    sed -n 's/^version[[:space:]]*=[[:space:]]*"\([^"]*\)".*/\1/p' \
        "$code_root/pyproject.toml" | head -n 1
}

require_docker() {
    command -v docker >/dev/null 2>&1 || fail "docker is required (install Docker Engine with Compose v2)"
    docker compose version >/dev/null 2>&1 || fail "Docker Compose v2 is required: install the compose plugin (docker compose version must succeed)"
    command -v curl >/dev/null 2>&1 || fail "curl is required to check service readiness"
}

# Read one KEY from an env file as plain data (no shell evaluation): an
# optional leading `export `, one pair of matching outer quotes and an
# unquoted trailing `#` comment are handled the way Docker Compose reads the
# file (scripts/deployment_manifest.py::_parse_env_var does the same). The
# last assignment wins. Returns 1 when the file or the key is absent.
env_file_value() {
    [ -f "$1" ] || return 1
    awk -v key="$2" '
        {
            line = $0
            sub(/\r$/, "", line)
            sub(/^[ \t]+/, "", line)
            sub(/[ \t]+$/, "", line)
            if (line == "" || substr(line, 1, 1) == "#") next
            if (substr(line, 1, 7) == "export ") {
                line = substr(line, 8)
                sub(/^[ \t]+/, "", line)
            }
            eq = index(line, "=")
            if (eq == 0) next
            name = substr(line, 1, eq - 1)
            sub(/[ \t]+$/, "", name)
            if (name != key) next
            val = substr(line, eq + 1)
            sub(/^[ \t]+/, "", val)
            sub(/[ \t]+$/, "", val)
            first = substr(val, 1, 1)
            if (first == "\"" || first == "\047") {
                rest = substr(val, 2)
                endq = index(rest, first)
                if (endq > 0) {
                    trailing = substr(rest, endq + 1)
                    sub(/^[ \t]+/, "", trailing)
                    if (trailing == "" || substr(trailing, 1, 1) == "#") {
                        val = substr(rest, 1, endq - 1)
                        sub(/^[ \t]+/, "", val)
                        sub(/[ \t]+$/, "", val)
                    }
                }
            } else if (first == "#") {
                val = ""
            } else {
                if (match(val, /[ \t]+#/)) {
                    val = substr(val, 1, RSTART - 1)
                    sub(/[ \t]+$/, "", val)
                }
            }
            found = 1
            result = val
        }
        END {
            if (found) printf "%s", result
            else exit 1
        }
    ' "$1"
}

file_value() {
    env_file_value "$1" "$2"
}

# Print VALUE as the right-hand side of a .env assignment that Docker Compose
# and env_file_value both read back as the same literal. Compose expands
# $VAR in unquoted and double-quoted values and strips one pair of outer
# quotes, so values that start with a quote or carry $ or # are single-quoted
# (Compose takes single quotes literally); a shape that cannot be represented
# safely fails closed instead of being written corrupted.
env_file_rhs() {
    case "$1" in
        \'*)
            fail "cannot store a value starting with a single quote in .env safely; remove the leading quote or write the value by hand" ;;
        \"*)
            case "$1" in
                *\'*)
                    fail "cannot store a value starting with a double quote and containing a single quote in .env safely; remove one quote or write the value by hand" ;;
            esac
            printf "'%s'" "$1" ;;
        *'$'*|*'#'*)
            case "$1" in
                *\'*)
                    fail "cannot store a value containing both a single quote and a dollar sign or hash in .env safely; remove one character or write the value by hand" ;;
            esac
            printf "'%s'" "$1" ;;
        *) printf '%s' "$1" ;;
    esac
}

env_value() {
    file_value "$code_root/.env" "$1"
}

require_env() {
    name=$1
    value=$(env_value "$name" || true)
    [ -n "$value" ] || fail "$name is empty in .env. Edit $code_root/.env before running setup."
}

warn_if_empty() {
    name=$1
    value=$(env_value "$name" || true)
    [ -n "$value" ] || printf 'setup: warning: %s is empty in .env; the bot will refuse that path.\n' "$name" >&2
}

ensure_layout() {
    mkdir -p "$code_root/data" "$code_root/state" "$code_root/state-api"
    chmod 700 "$code_root/state" "$code_root/state-api"
    if [ "$with_web" = 1 ]; then
        mkdir -p "$code_root/state-web"
        chmod 700 "$code_root/state-web"
    fi
    if [ "$with_telegram" = 1 ]; then
        mkdir -p "$code_root/state-telegram" "$code_root/state-telegram/state"
        chmod 700 "$code_root/state-telegram" "$code_root/state-telegram/state"
    fi
    if [ ! -f "$code_root/.env" ]; then
        [ -f "$code_root/deploy/env.example" ] || fail "deploy/env.example is missing"
        cp "$code_root/deploy/env.example" "$code_root/.env"
        printf 'setup: created .env from deploy/env.example; review the model settings.\n'
    fi
    chmod 600 "$code_root/.env"
}

# Read WUWATERM_API_KNOWLEDGE_DB_PATH through the same .env parser as every
# other setting: optional `export `, paired outer quotes and unquoted trailing
# comments all behave alike.
env_kb_raw_value() {
    env_file_value "$code_root/.env" WUWATERM_API_KNOWLEDGE_DB_PATH
}

# Resolve and validate WUWATERM_API_KNOWLEDGE_DB_PATH from .env.
# Sets kb_configured (0/1), kb_relpath (data/<rel>), kb_host_path, kb_path_error.
# Returns 0 when disabled or valid, 1 when enabled with an invalid/unsafe path.
# An unset variable (absent or commented out) defaults to the companion file
# at data/knowledge.db. An explicitly empty value, or off/none/disabled in any
# case, disables the knowledge database even if a leftover data/knowledge.db
# exists on disk, preserving the choice an existing .env may already carry.
resolve_knowledge_db_path() {
    kb_configured=0
    kb_relpath=
    kb_host_path=
    kb_path_error=
    if ! kb_raw=$(env_kb_raw_value); then
        kb_raw="/app/data/knowledge.db"
    fi
    if [ -z "$kb_raw" ]; then
        return 0
    fi
    kb_raw_lower=$(printf '%s' "$kb_raw" | tr '[:upper:]' '[:lower:]')
    case "$kb_raw_lower" in
        off|none|disabled) return 0 ;;
    esac
    kb_configured=1
    if [ -L "$code_root/.env" ]; then
        kb_path_error=".env must not be a symlink when the knowledge database is enabled; set WUWATERM_API_KNOWLEDGE_DB_PATH=off to disable it"
        return 1
    fi
    case "$kb_raw" in
        /app/data/*) kb_relpath="data/${kb_raw#/app/data/}" ;;
        data/*) kb_relpath="$kb_raw" ;;
        *)
            kb_path_error="WUWATERM_API_KNOWLEDGE_DB_PATH must be under /app/data/ or data/ (got: $kb_raw)"
            return 1 ;;
    esac
    if [ "${#kb_relpath}" -gt 200 ]; then
        kb_path_error="WUWATERM_API_KNOWLEDGE_DB_PATH exceeds 200 characters"
        return 1
    fi
    case "$kb_relpath" in
        *[[:space:]]*|*[[:cntrl:]]*|*\\*)
            kb_path_error="WUWATERM_API_KNOWLEDGE_DB_PATH contains invalid whitespace, control or backslash characters"
            return 1 ;;
    esac
    kb_rest=${kb_relpath#data/}
    case "$kb_rest" in
        ""|/*|*/|*//*)
            kb_path_error="WUWATERM_API_KNOWLEDGE_DB_PATH contains an empty or malformed path segment: $kb_relpath"
            return 1 ;;
    esac
    kb_first_seg=${kb_rest%%/*}
    case "$kb_first_seg" in
        candidates|deployment-backups|wutheringdata)
            kb_path_error="WUWATERM_API_KNOWLEDGE_DB_PATH must not point inside data/$kb_first_seg/"
            return 1 ;;
    esac
    case "$kb_relpath" in
        data/terms.db|data/terms.candidate.db|data/knowledge.candidate.db)
            kb_path_error="WUWATERM_API_KNOWLEDGE_DB_PATH must not point to $kb_relpath"
            return 1 ;;
        *-wal|*-shm|*-journal)
            kb_path_error="WUWATERM_API_KNOWLEDGE_DB_PATH must not point to a SQLite sidecar file"
            return 1 ;;
    esac
    if [ -L "$code_root/data" ]; then
        kb_path_error="data/ must not be a symlink when WUWATERM_API_KNOWLEDGE_DB_PATH is configured"
        return 1
    fi
    kb_cursor="$code_root/data"
    kb_remaining=$kb_rest
    while [ -n "$kb_remaining" ]; do
        case "$kb_remaining" in
            */*)
                kb_seg=${kb_remaining%%/*}
                kb_remaining=${kb_remaining#*/}
                kb_is_leaf=0 ;;
            *)
                kb_seg=$kb_remaining
                kb_remaining=
                kb_is_leaf=1 ;;
        esac
        case "$kb_seg" in
            ""|"."|"..")
                kb_path_error="WUWATERM_API_KNOWLEDGE_DB_PATH must not contain '.' or '..' segments"
                return 1 ;;
        esac
        kb_cursor="$kb_cursor/$kb_seg"
        if [ -L "$kb_cursor" ]; then
            kb_path_error="WUWATERM_API_KNOWLEDGE_DB_PATH must not cross or target a symlink: $kb_relpath"
            return 1
        fi
        if [ "$kb_is_leaf" = 0 ]; then
            if [ -e "$kb_cursor" ] && [ ! -d "$kb_cursor" ]; then
                kb_path_error="WUWATERM_API_KNOWLEDGE_DB_PATH parent is not a directory: $kb_relpath"
                return 1
            fi
        else
            if [ -e "$kb_cursor" ] && [ ! -f "$kb_cursor" ]; then
                kb_path_error="WUWATERM_API_KNOWLEDGE_DB_PATH target must be a regular file: $kb_relpath"
                return 1
            fi
        fi
    done
    kb_host_path="$code_root/$kb_relpath"
    return 0
}

# Read the model API key with terminal echo off, so it cannot land in the
# scrollback or a captured log. Echo is disabled before the prompt prints,
# and the key is validated and written by the caller - never echoed here.
read_secret_key() {
    stty -echo 2>/dev/null || true
    trap 'stty echo 2>/dev/null || true; printf "\n"; exit 130' INT TERM HUP
    printf 'setup: API key (input hidden): '
    wizard_key_rc=0
    IFS= read -r wizard_key || wizard_key_rc=$?
    trap - INT TERM HUP
    stty echo 2>/dev/null || true
    printf '\n'
    if [ "$wizard_key_rc" -ne 0 ]; then
        fail "model setup was interrupted while reading the API key; edit $code_root/.env yourself and re-run setup (nothing was written)"
    fi
}

wizard_read_line() {
    printf 'setup: %s' "$1"
    IFS= read -r wizard_line || fail "model setup was interrupted; edit $code_root/.env yourself and re-run setup (nothing was written)"
}

# Replace the given model assignments in .env in one atomic mktemp + mv. An
# empty right-hand side leaves that key alone; a non-empty one is already a
# .env-safe value (see env_file_rhs). Duplicate lines for a written key
# collapse to one, and an `export ` prefix is preserved.
write_model_env() {
    wme_tmp=$(mktemp "$code_root/.env.wizard.XXXXXX") \
        || fail "could not create a temporary file beside $code_root/.env; nothing was written"
    if ! (umask 077
        WUWATERM_WIZARD_URL="$1" WUWATERM_WIZARD_KEY="$2" WUWATERM_WIZARD_MODEL="$3" \
        WUWATERM_WIZARD_PROFILE="${4:-}" WUWATERM_WIZARD_LLM_TIMEOUT="${5:-}" \
        WUWATERM_WIZARD_REQ_TIMEOUT="${6:-}" awk '
            BEGIN {
                replaced_url = replaced_key = replaced_model = 0
                replaced_profile = replaced_llm_timeout = replaced_req_timeout = 0
                url_key = "WUWATERM_OPENAI_BASE_URL"; url_val = ENVIRON["WUWATERM_WIZARD_URL"]
                api_key = "WUWATERM_OPENAI_API_KEY"; api_val = ENVIRON["WUWATERM_WIZARD_KEY"]
                model_key = "WUWATERM_OPENAI_MODEL"; model_val = ENVIRON["WUWATERM_WIZARD_MODEL"]
                profile_key = "WUWATERM_PROVIDER_PROFILE"; profile_val = ENVIRON["WUWATERM_WIZARD_PROFILE"]
                llm_t_key = "WUWATERM_API_LLM_TIMEOUT_SECONDS"; llm_t_val = ENVIRON["WUWATERM_WIZARD_LLM_TIMEOUT"]
                req_t_key = "WUWATERM_API_REQUEST_TIMEOUT_SECONDS"; req_t_val = ENVIRON["WUWATERM_WIZARD_REQ_TIMEOUT"]
                url_pat = "^[[:space:]]*(export[[:space:]]+)?" url_key "[[:space:]]*="
                key_pat = "^[[:space:]]*(export[[:space:]]+)?" api_key "[[:space:]]*="
                model_pat = "^[[:space:]]*(export[[:space:]]+)?" model_key "[[:space:]]*="
                profile_pat = "^[[:space:]]*(export[[:space:]]+)?" profile_key "[[:space:]]*="
                llm_t_pat = "^[[:space:]]*(export[[:space:]]+)?" llm_t_key "[[:space:]]*="
                req_t_pat = "^[[:space:]]*(export[[:space:]]+)?" req_t_key "[[:space:]]*="
            }
            url_val != "" && $0 ~ url_pat {
                if (!replaced_url) {
                    prefix = ""
                    if (match($0, /^[[:space:]]*export[[:space:]]+/)) prefix = "export "
                    print prefix url_key "=" url_val
                    replaced_url = 1
                }
                next
            }
            api_val != "" && $0 ~ key_pat {
                if (!replaced_key) {
                    prefix = ""
                    if (match($0, /^[[:space:]]*export[[:space:]]+/)) prefix = "export "
                    print prefix api_key "=" api_val
                    replaced_key = 1
                }
                next
            }
            model_val != "" && $0 ~ model_pat {
                if (!replaced_model) {
                    prefix = ""
                    if (match($0, /^[[:space:]]*export[[:space:]]+/)) prefix = "export "
                    print prefix model_key "=" model_val
                    replaced_model = 1
                }
                next
            }
            profile_val != "" && $0 ~ profile_pat {
                if (!replaced_profile) {
                    prefix = ""
                    if (match($0, /^[[:space:]]*export[[:space:]]+/)) prefix = "export "
                    print prefix profile_key "=" profile_val
                    replaced_profile = 1
                }
                next
            }
            llm_t_val != "" && $0 ~ llm_t_pat {
                if (!replaced_llm_timeout) {
                    prefix = ""
                    if (match($0, /^[[:space:]]*export[[:space:]]+/)) prefix = "export "
                    print prefix llm_t_key "=" llm_t_val
                    replaced_llm_timeout = 1
                }
                next
            }
            req_t_val != "" && $0 ~ req_t_pat {
                if (!replaced_req_timeout) {
                    prefix = ""
                    if (match($0, /^[[:space:]]*export[[:space:]]+/)) prefix = "export "
                    print prefix req_t_key "=" req_t_val
                    replaced_req_timeout = 1
                }
                next
            }
            { print }
            END {
                if (url_val != "" && !replaced_url) print url_key "=" url_val
                if (api_val != "" && !replaced_key) print api_key "=" api_val
                if (model_val != "" && !replaced_model) print model_key "=" model_val
                if (profile_val != "" && !replaced_profile) print profile_key "=" profile_val
                if (llm_t_val != "" && !replaced_llm_timeout) print llm_t_key "=" llm_t_val
                if (req_t_val != "" && !replaced_req_timeout) print req_t_key "=" req_t_val
            }
        ' "$code_root/.env" >"$wme_tmp"); then
        rm -f "$wme_tmp"
        fail "could not prepare updated $code_root/.env; nothing was written"
    fi
    chmod 600 "$wme_tmp"
    mv -f "$wme_tmp" "$code_root/.env" || { rm -f "$wme_tmp"; fail "could not write $code_root/.env"; }
    chmod 600 "$code_root/.env"
}

# First-run wizard for the three model settings. Only ever called from an
# interactive terminal; values are written into the mode-0600 .env in a
# single atomic mktemp replace, and the key is never printed. A symlinked
# .env is refused up front so that replace can never follow or swap through
# a link. A setting that is already present is never overwritten: with an
# endpoint and a model configured, the wizard asks only for the missing key.
prompt_llm_wizard() {
    if [ -L "$code_root/.env" ]; then
        fail ".env must not be a symlink while the wizard writes model settings into it; use a regular .env file (mode 0600) instead"
    fi
    wizard_url=$(env_value WUWATERM_OPENAI_BASE_URL || true)
    wizard_key=$(env_value WUWATERM_OPENAI_API_KEY || true)
    wizard_model=$(env_value WUWATERM_OPENAI_MODEL || true)
    wizard_write_url=0
    wizard_write_key=0
    wizard_write_model=0
    if [ -n "$wizard_url" ] || [ -n "$wizard_model" ]; then
        printf 'setup: keeping the configured model settings; filling only the empty ones.\n'
        if [ -n "$wizard_url" ]; then
            printf 'setup: base URL %s\n' "$wizard_url"
        else
            wizard_read_line 'Base URL (for example https://provider.example/v1): '
            wizard_url=$wizard_line
            wizard_write_url=1
        fi
        if [ -n "$wizard_model" ]; then
            printf 'setup: model %s\n' "$wizard_model"
        else
            wizard_read_line 'Model name: '
            wizard_model=$wizard_line
            wizard_write_model=1
        fi
    else
        printf 'setup: model settings are empty in .env; sentence translation needs an OpenAI-compatible model.\n'
        printf 'setup:   1) DeepSeek (recommended) - https://api.deepseek.com/v1, model deepseek-chat\n'
        printf 'setup:   2) OpenAI - https://api.openai.com/v1\n'
        printf 'setup:   3) Custom OpenAI-compatible endpoint\n'
        printf 'setup:   4) No model yet - dictionary lookup and review only\n'
        wizard_choice=
        while :; do
            printf 'setup: choice [1]: '
            IFS= read -r wizard_choice || fail "model setup was interrupted; edit $code_root/.env yourself and re-run setup (nothing was written)"
            [ -n "$wizard_choice" ] || wizard_choice=1
            case "$wizard_choice" in
                1|2|3|4) break ;;
                *)
                    printf 'setup: please enter 1, 2, 3 or 4.\n' >&2
                    wizard_choice= ;;
            esac
        done
        if [ "$wizard_choice" = 4 ]; then
            llm_skipped=1
            printf 'setup: continuing without a model; exact lookup and review work, sentence translation will report llm_unavailable.\n'
            return 0
        fi
        case "$wizard_choice" in
            1)
                wizard_url='https://api.deepseek.com/v1'
                wizard_model='deepseek-chat' ;;
            2)
                wizard_url='https://api.openai.com/v1'
                wizard_read_line 'OpenAI model [gpt-4o-mini]: '
                wizard_model=${wizard_line:-gpt-4o-mini} ;;
            3)
                wizard_read_line 'Base URL (for example https://provider.example/v1): '
                wizard_url=$wizard_line
                wizard_read_line 'Model name: '
                wizard_model=$wizard_line ;;
        esac
        wizard_write_url=1
        wizard_write_model=1
    fi
    case "$wizard_url" in
        ''|*[[:space:]]*|*[[:cntrl:]]*)
            fail "the base URL is empty or invalid; edit $code_root/.env yourself and re-run setup (nothing was written)" ;;
    esac
    case "$wizard_model" in
        ''|*[[:space:]]*|*[[:cntrl:]]*)
            fail "the model name is empty or invalid; edit $code_root/.env yourself and re-run setup (nothing was written)" ;;
    esac
    if [ -z "$wizard_key" ]; then
        read_secret_key
        wizard_write_key=1
        case "$wizard_key" in
            ''|*[[:space:]]*|*[[:cntrl:]]*)
                fail "the API key is empty or contains whitespace or control characters; edit $code_root/.env yourself and re-run setup (nothing was written)" ;;
        esac
    fi
    wizard_rhs_url=
    wizard_rhs_key=
    wizard_rhs_model=
    wizard_rhs_profile=
    wizard_rhs_llm_timeout=
    wizard_rhs_req_timeout=
    if [ "$wizard_write_url" = 1 ]; then wizard_rhs_url=$(env_file_rhs "$wizard_url"); fi
    if [ "$wizard_write_key" = 1 ]; then wizard_rhs_key=$(env_file_rhs "$wizard_key"); fi
    if [ "$wizard_write_model" = 1 ]; then wizard_rhs_model=$(env_file_rhs "$wizard_model"); fi
    if [ "${wizard_choice:-}" = 2 ] || [ "${wizard_choice:-}" = 3 ]; then
        wizard_is_deepseek=0
        wizard_url_lc=$(printf '%s' "$wizard_url" | tr '[:upper:]' '[:lower:]')
        wizard_model_lc=$(printf '%s' "$wizard_model" | tr '[:upper:]' '[:lower:]')
        case "$wizard_url_lc" in
            *://deepseek.com|*://deepseek.com/*|*://*.deepseek.com|*://*.deepseek.com/*) wizard_is_deepseek=1 ;;
        esac
        case "$wizard_model_lc" in
            deepseek*|*/deepseek*) wizard_is_deepseek=1 ;;
        esac
        if [ "$wizard_is_deepseek" = 0 ]; then
            if [ -z "$(env_value WUWATERM_PROVIDER_PROFILE || true)" ]; then
                wizard_rhs_profile='openai'
            fi
            wizard_cur_llm_timeout=$(env_value WUWATERM_API_LLM_TIMEOUT_SECONDS || true)
            if [ -z "$wizard_cur_llm_timeout" ] || [ "$wizard_cur_llm_timeout" = "45" ]; then
                wizard_rhs_llm_timeout='120'
            fi
            wizard_cur_req_timeout=$(env_value WUWATERM_API_REQUEST_TIMEOUT_SECONDS || true)
            if [ -z "$wizard_cur_req_timeout" ] || [ "$wizard_cur_req_timeout" = "90" ]; then
                wizard_rhs_req_timeout='180'
            fi
        fi
    fi
    write_model_env "$wizard_rhs_url" "$wizard_rhs_key" "$wizard_rhs_model" \
        "$wizard_rhs_profile" "$wizard_rhs_llm_timeout" "$wizard_rhs_req_timeout"
    printf 'setup: model settings written to .env (mode 0600); the API key was not printed.\n'
    if [ -n "$wizard_rhs_profile" ] || [ -n "$wizard_rhs_llm_timeout" ]; then
        printf 'setup: non-DeepSeek defaults applied (WUWATERM_PROVIDER_PROFILE=openai; raise WUWATERM_API_LLM_TIMEOUT_SECONDS up to 300 in .env for slower reasoning models).\n'
    fi
}

validate_config() {
    # Sentence translation is the product; exact lookup alone needs no model,
    # but a configuration that cannot translate is not a finished install.
    # In an interactive terminal a first-time operator may fill the three
    # model settings through the wizard above, or explicitly choose
    # dictionary-only mode there. Without a terminal, or with
    # --non-interactive, empty settings fail closed at once (the require_env
    # calls below) instead of waiting on input nobody will type.
    vc_llm_base=$(env_value WUWATERM_OPENAI_BASE_URL || true)
    vc_llm_key=$(env_value WUWATERM_OPENAI_API_KEY || true)
    vc_llm_model=$(env_value WUWATERM_OPENAI_MODEL || true)
    if [ -z "$vc_llm_base" ] || [ -z "$vc_llm_key" ] || [ -z "$vc_llm_model" ]; then
        if [ "$non_interactive" = 0 ] && [ -t 0 ]; then
            prompt_llm_wizard
        fi
    fi
    if [ "$llm_skipped" != 1 ]; then
        require_env WUWATERM_OPENAI_BASE_URL
        require_env WUWATERM_OPENAI_API_KEY
        require_env WUWATERM_OPENAI_MODEL
    fi
    resolve_knowledge_db_path || fail "$kb_path_error"
    if [ "$with_telegram" = 1 ]; then
        existing_tg_token=$(file_value "$code_root/state-telegram/telegram.env" TELEGRAM_BOT_TOKEN || true)
        if [ -z "$existing_tg_token" ]; then
            require_env TELEGRAM_BOT_TOKEN
        fi
        existing_tg_owner=$(file_value "$code_root/state-telegram/telegram.env" OWNER_USER_ID || true)
        if [ -z "$existing_tg_owner" ]; then
            warn_if_empty OWNER_USER_ID
        fi
    fi
    if [ "$with_web" = 1 ]; then
        resolve_web_origin
        resolve_web_prefix
    fi
    if [ "$with_windows" = 1 ]; then
        case "$windows_product_release" in
            v[0-9]*) ;;
            *) fail "WUWATERM_WINDOWS_VERSION must look like $DEFAULT_WINDOWS_VERSION, not: $windows_product_release" ;;
        esac
    fi
}

# The Web process needs its external HTTPS origin: it is the only origin an
# unsafe request is allowed to come from, and the session cookie is Secure.
# Re-running --with-web reuses the value already in state-web/web.env.
resolve_web_origin() {
    if [ -z "$web_origin" ]; then
        web_origin=${WUWATERM_WEB_ORIGIN:-}
    fi
    if [ -z "$web_origin" ]; then
        web_origin=$(file_value "$code_root/state-web/web.env" WUWATERM_WEB_ORIGIN || true)
    fi
    [ -n "$web_origin" ] \
        || fail "--with-web needs the external HTTPS origin: pass --web-origin https://wuwaterm.example (the proxy terminates TLS and the Web process issues a Secure session cookie)."
    web_origin=${web_origin%/}
    case "$web_origin" in
        https://*) ;;
        *) fail "--web-origin must be an https:// origin such as https://wuwaterm.example" ;;
    esac
    host=${web_origin#https://}
    case "$host" in
        ""|*/*|*'?'*|*'#'*|*@*|*' '*) fail "--web-origin must be an origin only: no path, trailing slash, query, fragment or credentials" ;;
    esac
}

# The URL prefix selects the Web package variant and is stored in
# state-web/web.env. Re-running --with-web without --web-prefix keeps the
# prefix already stored there, so an origin-only change or adding another
# surface does not silently turn a /private install into a root one. Clearing
# the prefix takes an explicit --web-prefix / (or --web-prefix "").
resolve_web_prefix() {
    if [ "$web_prefix_set" = 0 ]; then
        web_prefix=$(file_value "$code_root/state-web/web.env" WUWATERM_WEB_BASE_PATH || true)
    fi
    case "$web_prefix" in
        "") ;;
        /*) web_prefix=${web_prefix%/} ;;
        *) fail "WUWATERM_WEB_BASE_PATH in $code_root/state-web/web.env must start with /, not: $web_prefix" ;;
    esac
}

wait_until() {
    wu_max=$1
    wu_msg=$2
    shift 2
    wu_tries=0
    while [ "$wu_tries" -lt "$wu_max" ]; do
        if "$@" >/dev/null 2>&1; then
            return 0
        fi
        wu_tries=$((wu_tries + 1))
        sleep 2
    done
    fail "$wu_msg"
}

wait_for_ready() {
    wait_until 60 "$2 did not become ready at $1" curl -fsS --max-time 3 "$1"
}

ensure_api_image() {
    [ "${api_image_ready:-0}" = 1 ] && return 0
    if [ "$build_local" = 1 ]; then
        compose build wuwaterm-api \
            || fail "could not build the local wuwaterm-api image"
    else
        [ -n "$image_tag" ] || fail "set --image-tag or WUWATERM_IMAGE_TAG for the official images"
        compose pull wuwaterm-api \
            || fail "could not pull the official image $image_tag; publish that release or pass --build-local"
    fi
    api_image_ready=1
}

start_api() {
    ensure_api_image
    compose up -d --no-build wuwaterm-api
    wait_for_ready "http://127.0.0.1:$(api_port)/readyz" "wuwaterm-api"
}

api_port() {
    value=$(env_value WUWATERM_API_PORT || true)
    printf '%s' "${value:-8788}"
}

ensure_builder_image() {
    [ "${builder_ready:-0}" = 1 ] && return 0
    if [ "$build_local" = 1 ]; then
        compose build wuwaterm-builder \
            || fail "could not build the local wuwaterm-builder image"
    else
        compose pull wuwaterm-builder \
            || fail "could not pull the official builder image $image_tag; publish that release or pass --build-local"
    fi
    builder_ready=1
}

cleanup_candidate() {
    rm -f "$1" "$1-wal" "$1-shm" "$1-journal"
}

# Usage: reject_sidecars HOST_PATH SHOWN_PATH CANDIDATE_PATH
reject_sidecars() {
    sidecars=
    for suffix in -wal -shm -journal; do
        if [ -e "$1$suffix" ] || [ -L "$1$suffix" ]; then
            sidecars="${sidecars:+$sidecars, }$2$suffix"
        fi
    done
    [ -n "$sidecars" ] || return 0
    cleanup_candidate "$3" || true
    if [ -e "$1" ] || [ -L "$1" ]; then
        fail "refusing to reuse or promote $2 while leftover SQLite sidecar file(s) exist ($sidecars); stop any writer process and safely checkpoint or recover the database before retrying"
    fi
    fail "refusing to build or promote $2 while orphaned SQLite sidecar file(s) exist without the main database ($sidecars); inspect and manually remove or recover these orphaned files before retrying"
}

terms_fail() {
    cleanup_candidate "$terms_candidate" || true
    fail "$1$terms_kept"
}

# Verify an existing companion knowledge.db via wuwaterm-builder.
# Callers must run ensure_builder_image beforehand (outside any `if` condition
# so POSIX `set -e` cannot be masked).
verify_existing_kb_via_builder() {
    compose run --rm -T --no-deps --entrypoint python wuwaterm-builder \
        scripts/verify_knowledge_db.py "/app/$kb_relpath" \
        --terms-db /app/data/terms.db --require-source-commit
}

build_data() {
    builder_ready=0
    data_refreshed=0
    # Stage 1: terminology database (terms.db).
    terms_host="$code_root/data/terms.db"
    terms_candidate="$code_root/data/terms.candidate.db"
    terms_kept=
    terms_current=0
    terms_profile=$(env_value WUWATERM_SOURCE_PROFILE || true)
    if [ -L "$terms_host" ] || { [ -e "$terms_host" ] && [ ! -f "$terms_host" ]; }; then
        fail "refusing to use unsafe target for data/terms.db (must be a regular file, not a symlink)"
    fi
    reject_sidecars "$terms_host" data/terms.db "$terms_candidate"
    if [ ! -f "$terms_host" ]; then
        printf 'setup: data/terms.db is missing; building it from the pinned upstream source.\n'
    else
        ensure_api_image
        if compose run --rm -T --no-deps --entrypoint python wuwaterm-api \
            scripts/verify_db.py /app/data/terms.db --profile "${terms_profile:-arikatsu}" \
            --require-current-builder; then
            printf 'setup: data/terms.db already present and verified; keeping it.\n'
            terms_current=1
        else
            printf 'setup: data/terms.db does not match this release; rebuilding it while the current one stays in place.\n'
            terms_kept="; the previous data/terms.db was kept untouched"
        fi
    fi
    if [ "$terms_current" = 0 ]; then
        cleanup_candidate "$terms_candidate" \
            || terms_fail "could not clear leftover candidate at data/terms.candidate.db"
        printf 'setup: this fetches roughly a gigabyte unless data/wutheringdata is already there, and can fail part-way; re-running resumes it.\n'
        ensure_builder_image
        compose run --rm wuwaterm-builder refresh-data \
            || terms_fail "could not refresh the upstream source for data/terms.db"
        data_refreshed=1
        compose run --rm -e WUWATERM_DB_PATH=/app/data/terms.candidate.db wuwaterm-builder build-db --atomic \
            || terms_fail "the builder failed to build data/terms.db"
        compose run --rm -e WUWATERM_DB_PATH=/app/data/terms.candidate.db wuwaterm-builder verify-db --require-current-builder \
            || terms_fail "the built candidate for data/terms.db failed verify-db"
        if [ -L "$terms_candidate" ] || [ ! -f "$terms_candidate" ]; then
            terms_fail "the builder did not produce a regular file at data/terms.candidate.db"
        fi
        if [ -L "$terms_host" ] || { [ -e "$terms_host" ] && { [ -z "$terms_kept" ] || [ ! -f "$terms_host" ]; }; }; then
            terms_fail "data/terms.db appeared or changed while building; refusing to overwrite it"
        fi
        reject_sidecars "$terms_host" data/terms.db "$terms_candidate"
        mv -f "$terms_candidate" "$terms_host" \
            || terms_fail "could not promote data/terms.candidate.db to data/terms.db"
        printf 'setup: data/terms.db is in place.\n'
    fi

    # Stage 2: companion knowledge database (on by default; an explicit
    # off/none/disabled or empty value in .env is the only opt-out).
    kb_candidate_host="$code_root/data/knowledge.candidate.db"
    resolve_knowledge_db_path || fail "$kb_path_error"
    [ "$kb_configured" = 1 ] || return 0
    reject_sidecars "$kb_host_path" "$kb_relpath" "$kb_candidate_host"
    if [ -f "$kb_host_path" ]; then
        ensure_api_image
        if compose run --rm -T --no-deps --entrypoint python wuwaterm-api \
            scripts/verify_knowledge_db.py "/app/$kb_relpath" \
            --terms-db /app/data/terms.db --require-source-commit; then
            printf 'setup: %s already present and verified against data/terms.db; keeping it.\n' "$kb_relpath"
            return 0
        fi
        printf 'setup: %s was not verified by the API image; falling back to builder verification.\n' "$kb_relpath"
        ensure_builder_image
        if verify_existing_kb_via_builder; then
            printf 'setup: %s already present and verified against data/terms.db; keeping it.\n' "$kb_relpath"
            return 0
        fi
        printf 'setup: %s failed verification against data/terms.db; rebuilding it.\n' "$kb_relpath"
    else
        printf 'setup: %s is missing; building companion knowledge database against data/terms.db.\n' "$kb_relpath"
        ensure_builder_image
    fi
    terms_source_rc=0
    compose run --rm -T --no-deps --entrypoint python wuwaterm-builder \
        scripts/verify_knowledge_db.py --check-terms-source /app/data/terms.db \
        || terms_source_rc=$?
    if [ "$terms_source_rc" -eq 3 ]; then
        fail "data/terms.db was built from a different upstream data commit than this builder's pinned source; refusing to download upstream data or rebuild $kb_relpath. Update both data/terms.db and $kb_relpath together (for example with deploy/vps-update.sh or the coordinated Upgrade steps in docs/self-hosting.md)"
    elif [ "$terms_source_rc" -ne 0 ]; then
        fail "could not verify data/terms.db source commit before building $kb_relpath (exit $terms_source_rc)"
    fi
    cleanup_candidate "$kb_candidate_host" \
        || fail "could not clear leftover candidate at data/knowledge.candidate.db; any existing $kb_relpath was kept untouched"
    if [ "$data_refreshed" != 1 ] && [ ! -d "$code_root/data/wutheringdata" ]; then
        printf 'setup: data/wutheringdata is missing; refreshing pinned upstream source for %s.\n' "$kb_relpath"
        compose run --rm wuwaterm-builder refresh-data
        data_refreshed=1
    fi
    if ! compose run --rm \
        -e WUWATERM_DB_PATH=/app/data/terms.db \
        -e WUWATERM_KNOWLEDGE_DB_PATH=/app/data/knowledge.candidate.db \
        wuwaterm-builder build-kb --atomic; then
        cleanup_candidate "$kb_candidate_host" || true
        fail "the builder failed to build $kb_relpath"
    fi
    if ! compose run --rm \
        -e WUWATERM_DB_PATH=/app/data/terms.db \
        -e WUWATERM_KNOWLEDGE_DB_PATH=/app/data/knowledge.candidate.db \
        wuwaterm-builder verify-kb; then
        cleanup_candidate "$kb_candidate_host" || true
        fail "the built candidate for $kb_relpath failed verify-kb against data/terms.db"
    fi
    if [ -L "$kb_candidate_host" ] || [ ! -f "$kb_candidate_host" ]; then
        cleanup_candidate "$kb_candidate_host" || true
        fail "the builder did not produce a regular file at data/knowledge.candidate.db"
    fi
    if ! resolve_knowledge_db_path; then
        cleanup_candidate "$kb_candidate_host" || true
        fail "$kb_path_error"
    fi
    kb_parent=$(dirname -- "$kb_host_path")
    mkdir -p "$kb_parent"
    if [ -L "$kb_parent" ] || [ -L "$kb_host_path" ] || { [ -e "$kb_host_path" ] && [ ! -f "$kb_host_path" ]; }; then
        cleanup_candidate "$kb_candidate_host" || true
        fail "refusing to promote companion knowledge database across unsafe target: $kb_relpath"
    fi
    reject_sidecars "$kb_host_path" "$kb_relpath" "$kb_candidate_host"
    if ! mv -f "$kb_candidate_host" "$kb_host_path"; then
        cleanup_candidate "$kb_candidate_host" || true
        fail "could not promote data/knowledge.candidate.db to $kb_relpath"
    fi
    printf 'setup: %s is in place.\n' "$kb_relpath"
}

# Print nothing secret: the caller only learns the device id and where the
# token was written. The secret is generated here, fed to the CLI on stdin and
# stored in one 600 file.
issue_device() {
    name=$1
    scopes=$2
    token_file=$3
    if [ -s "$token_file" ]; then
        printf 'setup: %s already holds a device token; keeping it.\n' "$token_file"
        return 0
    fi
    secret=$( (head -c 48 /dev/urandom | base64 | tr -d '\n') )
    [ -n "$secret" ] || fail "could not generate a device secret"
    secret_file="$code_root/state-api/.device-secret.$$"
    (umask 077; printf '%s' "$secret" >"$secret_file")
    output="$code_root/state-api/.device-issue.$$"
    if ! compose run --rm -T wuwaterm-api device issue --name "$name" \
        --scopes "$scopes" <"$secret_file" >"$output" 2>&1; then
        rm -f "$secret_file" "$output"
        fail "device issue failed for $name"
    fi
    rm -f "$secret_file"
    device_id=$(sed -n 's/^device_id: //p' "$output")
    if [ -z "$device_id" ]; then
        rm -f "$output"
        fail "device issue did not report a device id"
    fi
    rm -f "$output"
    (umask 077; printf 'wtd1.%s.%s\n' "$device_id" "$secret" >"$token_file")
    chmod 600 "$token_file"
    printf 'setup: issued device %s (%s); token written to %s.\n' "$device_id" "$name" "$token_file"
}

ensure_api_device() {
    token_file="$code_root/state-api/first-device.token"
    if [ -s "$token_file" ]; then
        printf 'setup: client device credential already present.\n'
        return 0
    fi
    listing=$(compose run --rm -T wuwaterm-api device list 2>/dev/null || true)
    if printf '%s' "$listing" | grep -q "  active  "; then
        printf 'setup: an active device already exists in the credential store; no new token written.\n'
        printf 'setup: issue another with: docker compose -f deploy/docker-compose.yml run --rm -T wuwaterm-api device issue --name <name>\n'
        return 0
    fi
    issue_device "setup" "translate,meta" "$token_file"
}

# WuwaTerm-Telegram is its own product: its own repository, release, OCI
# image, Compose file and state; Core does not embed its bot implementation.
# --with-telegram orchestrates that standalone product over the Core HTTP API
# (device token, telegram.env, verified OCI image, labeled container) instead
# of rebuilding its image here, which would drift from its own release pipeline.
telegram_product_repo=https://github.com/My-Denia/WuwaTerm-Telegram
# The Web product moved into this repository at 0.18.0: older releases are
# vX.Y.Z tags in My-Denia/WuwaTerm-Web, newer ones web-vX.Y.Z tags here.
web_legacy_repo=https://github.com/My-Denia/WuwaTerm-Web
web_core_repo=https://github.com/My-Denia/WuwaTerm
web_core_api=https://api.github.com/repos/My-Denia/WuwaTerm
windows_product_repo=https://github.com/My-Denia/WuwaTerm-Windows

# The releases these instructions name. contracts/products.json is the recorded
# snapshot and docs/products.md points readers at it, so when that file can be
# read its release tags ARE the default: a release bump then lands in one place
# instead of three. The constants stay for a checkout or a host without python3.
DEFAULT_TELEGRAM_VERSION=v0.20.0
DEFAULT_WEB_VERSION=web-v0.26.0
DEFAULT_WINDOWS_VERSION=v0.28.0

recorded_product_query() {
    [ -f "$code_root/contracts/products.json" ] || return 1
    command -v python3 >/dev/null 2>&1 || return 1
    python3 - "$code_root/contracts/products.json" "$@" 2>/dev/null <<'PY'
import json
import sys

path, mode, product_id = sys.argv[1:4]
extra = sys.argv[4:]
try:
    with open(path, encoding="utf-8") as stream:
        products = json.load(stream).get("products")
except (OSError, ValueError, AttributeError):
    raise SystemExit(1)
if not isinstance(products, list):
    raise SystemExit(1)

def product_tag(value):
    """A release tag without the Web repository's web- prefix."""
    if isinstance(value, str) and value.startswith("web-"):
        return value[4:]
    return value

def recorded_tag(value):
    """A tag this installer may select: vX.Y.Z, or web-vX.Y.Z for Web."""
    if not isinstance(value, str):
        return False
    if value.startswith("web-") and product_id != "web":
        return False
    value = product_tag(value)
    if not value.startswith("v"):
        return False
    parts = value[1:].split(".")
    return len(parts) == 3 and all(
        part.isdigit() and (part == "0" or not part.startswith("0")) for part in parts
    )

for product in products:
    if not isinstance(product, dict) or product.get("id") != product_id:
        continue
    release = product.get("release")
    if not isinstance(release, dict):
        continue
    if mode == "tag":
        tag = release.get("tag")
        if recorded_tag(tag):
            print(tag)
            raise SystemExit(0)
    elif mode == "sha256" and len(extra) == 2 and release.get("tag") == extra[0]:
        digests = release.get("asset_sha256")
        digest = digests.get(extra[1]) if isinstance(digests, dict) else None
        if isinstance(digest, str) and len(digest) == 64:
            print(digest)
            raise SystemExit(0)
    elif mode == "windows-zip" and len(extra) == 1 and release.get("tag") == extra[0]:
        for name in release.get("assets") or ():
            if isinstance(name, str) and name.endswith(".zip"):
                print(name)
                raise SystemExit(0)
raise SystemExit(1)
PY
}

recorded_product_tag() {
    recorded_product_query tag "$1"
}

recorded_product_asset_sha256() {
    recorded_product_query sha256 "$1" "$2" "$3"
}

recorded_windows_zip_name() {
    recorded_product_query windows-zip windows "$1"
}

telegram_product_default=$(recorded_product_tag telegram) || telegram_product_default=$DEFAULT_TELEGRAM_VERSION
web_product_default=$(recorded_product_tag web) || web_product_default=$DEFAULT_WEB_VERSION
windows_product_default=$(recorded_product_tag windows) || windows_product_default=$DEFAULT_WINDOWS_VERSION
telegram_product_release=${WUWATERM_TELEGRAM_VERSION:-$telegram_product_default}
web_product_release=${WUWATERM_WEB_VERSION:-$web_product_default}
windows_product_release=${WUWATERM_WINDOWS_VERSION:-$windows_product_default}
telegram_oci_archive=
telegram_image=
telegram_image_version=

# Copy the values this installation already has, and only those: a key that is
# empty or absent here stays out of the file, so the product's own defaults
# apply instead of an empty string that reads as unset anyway.
write_env_from_keys() {
    while IFS= read -r key; do
        value=$(env_value "$key" || true)
        [ -n "$value" ] || continue
        printf '%s=%s\n' "$key" "$value"
    done
}

write_env_atomic() {
    target=$1
    body_fn=$2
    scratch="$target.$$"
    # umask before the redirect: secret files must never exist with wider permissions.
    if ! (umask 077; exec >"$scratch"; "$body_fn"); then
        rm -f "$scratch"
        fail "cannot write $target"
    fi
    mv "$scratch" "$target" || { rm -f "$scratch"; fail "cannot write $target"; }
    chmod 600 "$target"
}

telegram_http_optional_env_keys() {
    cat <<'EOF'
OWNER_USER_ID
WUWATERM_LOG_LEVEL
WUWATERM_RATE_LIMIT_PER_MINUTE
WUWATERM_REDACTION_SECRET
WUWATERM_TR_REJECT_SILENT
WUWATERM_GROUP_TR_REJECT_TEXT
WUWATERM_PRIVATE_TR_REJECT_TEXT
WUWATERM_CHANNEL_AUTOTRANSLATE
WUWATERM_CHANNEL_MIN_CJK
WUWATERM_CHANNEL_MIN_LATIN
WUWATERM_CHANNEL_TEXT_LIMIT
WUWATERM_CHANNEL_CAPTION_LIMIT
WUWATERM_CHANNEL_MAX_PENDING
WUWATERM_CHANNEL_LLM_CALLS_PER_MINUTE
WUWATERM_CHANNEL_MAX_AGE_SECONDS
EOF
}

telegram_version_supports_http() {
    ver=$1
    case "$ver" in
        v[0-9]*) ;;
        *) return 1 ;;
    esac
    ver=${ver#v}
    ver=${ver%%-*}
    ver=${ver%%+*}
    old_ifs=$IFS
    IFS=.
    set -- $ver
    IFS=$old_ifs
    [ "$#" -ge 2 ] && [ "$#" -le 3 ] || return 1
    major=$1
    minor=$2
    case "$major" in ''|*[!0-9]*) return 1 ;; esac
    case "$minor" in ''|*[!0-9]*) return 1 ;; esac
    if [ "$#" -eq 3 ]; then
        patch=$3
        case "$patch" in ''|*[!0-9]*) return 1 ;; esac
    fi
    if [ "$major" -gt 0 ]; then
        return 0
    fi
    [ "$minor" -ge 7 ]
}

set_env_key_atomic() {
    env_file=$1
    env_key=$2
    env_val=$3
    tmp_env=$4
    (
        umask 077
        WUWATERM_SYNC_KEY="$env_key" WUWATERM_SYNC_VAL="$env_val" awk '
            BEGIN {
                replaced = 0
                key = ENVIRON["WUWATERM_SYNC_KEY"]
                val = ENVIRON["WUWATERM_SYNC_VAL"]
                pat = "^[[:space:]]*" key "[[:space:]]*="
            }
            $0 ~ pat {
                if (!replaced) {
                    print key "=" val
                    replaced = 1
                }
                next
            }
            { print }
            END {
                if (!replaced) print key "=" val
            }
        ' "$env_file" >"$tmp_env"
    ) && chmod 600 "$tmp_env" \
        || { rm -f "$tmp_env"; fail "could not prepare updated $env_file"; }
}

sync_telegram_env_value() {
    tmp_env="$1.tmp.$$"
    set_env_key_atomic "$1" "$2" "$3" "$tmp_env"
    mv -f "$tmp_env" "$1" \
        || { rm -f "$tmp_env"; fail "could not update $2 in $1"; }
}

write_telegram_http_env_body() {
    printf '# Written by deploy/setup.sh for WuwaTerm-Telegram (Core HTTP mode).\n'
    printf 'WUWATERM_CORE_MODE=http\n'
    printf 'WUWATERM_CORE_API_URL=http://127.0.0.1:%s\n' "$(api_port)"
    printf 'WUWATERM_CORE_API_TOKEN=%s\n' "$tg_http_token"
    printf 'WUWATERM_STATE_DIR=/app/state\n'
    printf 'WUWATERM_POLL_HEALTH=1\n'
    printf 'TELEGRAM_BOT_TOKEN=%s\n' "$tg_http_bot_token"
    telegram_http_optional_env_keys | write_env_from_keys
}

write_telegram_http_env() {
    tg_http_token=$2
    tg_http_bot_token=$(env_value TELEGRAM_BOT_TOKEN || true)
    [ -n "$tg_http_bot_token" ] || fail "TELEGRAM_BOT_TOKEN is empty in .env. Edit $code_root/.env before running setup."
    write_env_atomic "$1" write_telegram_http_env_body
}

# Detect unmanaged standalone Telegram containers before any destructive action.
# Only a container explicitly labeled org.wuwaterm.managed-by=setup.sh may be
# replaced by this script; existing Compose-managed or manually started
# Telegram containers fail closed so an operator deployment is never deleted and
# two pollers never race on one token.
preflight_telegram_containers() {
    [ "$with_telegram" = 1 ] || return 0
    if ! tg_compose_ids=$(docker ps -aq --filter label=com.docker.compose.service=wuwaterm-telegram 2>&1); then
        fail "could not inspect existing Compose-managed wuwaterm-telegram containers via docker ps: $tg_compose_ids"
    fi
    if [ -n "$tg_compose_ids" ]; then
        tg_compose_summary=
        for tg_cid in $tg_compose_ids; do
            tg_cstate=$(container_state "$tg_cid")
            tg_compose_summary="${tg_compose_summary:+$tg_compose_summary, }${tg_cid}(${tg_cstate:-unknown})"
        done
        fail "existing Compose-managed wuwaterm-telegram container(s) detected: $tg_compose_summary; stop and remove them via WuwaTerm-Telegram's docker compose before running --with-telegram (refusing to delete unmanaged containers or start dual pollers)"
    fi
    tg_named_state=$(container_state wuwaterm-telegram)
    if [ -n "$tg_named_state" ]; then
        tg_managed=$(docker inspect -f '{{ index .Config.Labels "org.wuwaterm.managed-by" }}' \
            wuwaterm-telegram 2>/dev/null || true)
        if [ "$tg_managed" != "setup.sh" ]; then
            fail "existing wuwaterm-telegram container (state: $tg_named_state) is not managed by deploy/setup.sh; stop and remove or migrate it manually before running --with-telegram (refusing to delete unmanaged containers)"
        fi
    fi
    # An old inline bot could keep its state beside terms.db. The container no
    # longer sees data/, so starting over it would silently lose that state.
    tg_unmoved=
    for tg_file in chat_settings.json channel_replies.json channel_queue.json; do
        if { [ -e "$code_root/data/$tg_file" ] || [ -L "$code_root/data/$tg_file" ]; } \
            && [ ! -e "$code_root/state-telegram/state/$tg_file" ]; then
            tg_unmoved="${tg_unmoved:+$tg_unmoved, }data/$tg_file"
        fi
    done
    [ -z "$tg_unmoved" ] \
        || fail "old bot state is still under $code_root: $tg_unmoved. The bot no longer reads data/. Copy each file to $code_root/state-telegram/state/ with mode 0600 and run setup again, or move the old files out of data/ to start empty"
}

resolve_telegram_package() {
    [ "$with_telegram" = 1 ] || return 0
    case "$telegram_product_release" in
        v[0-9]*) ;;
        *) fail "WUWATERM_TELEGRAM_VERSION must look like $DEFAULT_TELEGRAM_VERSION, not: $telegram_product_release" ;;
    esac
    tg_state="$code_root/state-telegram"
    tg_cached_ref=
    tg_cached_ver=
    if [ -s "$tg_state/image.ref" ]; then
        tg_cached_ref=$(head -n 1 "$tg_state/image.ref" | tr -d '\r')
    fi
    if [ -s "$tg_state/image.version" ]; then
        tg_cached_ver=$(head -n 1 "$tg_state/image.version" | tr -d '\r')
    fi
    if [ -n "$telegram_package" ]; then
        if [ -n "${WUWATERM_TELEGRAM_VERSION:-}" ] \
            && ! telegram_version_supports_http "$telegram_product_release"; then
            fail "WuwaTerm-Telegram $telegram_product_release does not include the HTTP Core backend (WUWATERM_CORE_API_URL / WUWATERM_CORE_API_TOKEN). HTTP Core orchestration requires >= v0.7.0 (default $DEFAULT_TELEGRAM_VERSION); unset WUWATERM_TELEGRAM_VERSION or pass a release >= v0.7.0"
        fi
    elif [ -z "${WUWATERM_TELEGRAM_VERSION:-}" ] \
        && [ "$tg_cached_ver" = "local-package" ] \
        && [ -n "$tg_cached_ref" ] \
        && docker image inspect "$tg_cached_ref" >/dev/null 2>&1; then
        telegram_image=$tg_cached_ref
        telegram_oci_archive=
        telegram_image_version=local-package
        printf 'setup: reusing the installed Telegram image %s (local-package).\n' "$telegram_image"
        return 0
    else
        if ! telegram_version_supports_http "$telegram_product_release"; then
            fail "WuwaTerm-Telegram $telegram_product_release does not include the HTTP Core backend (WUWATERM_CORE_API_URL / WUWATERM_CORE_API_TOKEN). HTTP Core orchestration requires >= v0.7.0 (default $DEFAULT_TELEGRAM_VERSION); unset WUWATERM_TELEGRAM_VERSION or pass a release >= v0.7.0, or pass --telegram-package <path> with a compatible OCI archive"
        fi
    fi
    mkdir -p "$tg_state" "$tg_state/state"
    chmod 700 "$tg_state" "$tg_state/state"
    if [ -z "$telegram_package" ] \
        && [ -n "$tg_cached_ref" ] \
        && [ "$tg_cached_ver" = "$telegram_product_release" ] \
        && docker image inspect "$tg_cached_ref" >/dev/null 2>&1; then
        telegram_image=$tg_cached_ref
        telegram_oci_archive=
        telegram_image_version=$telegram_product_release
        printf 'setup: reusing the installed Telegram image %s (%s).\n' "$telegram_image" "$telegram_product_release"
        return 0
    fi
    if [ -n "$telegram_package" ]; then
        [ -e "$telegram_package" ] || fail "--telegram-package path does not exist: $telegram_package"
        sums_file=
        if [ -d "$telegram_package" ]; then
            pkg_dir=$(CDPATH= cd -- "$telegram_package" && pwd -P)
            telegram_oci_archive="$pkg_dir/image.oci.tar"
            [ -f "$telegram_oci_archive" ] \
                || fail "--telegram-package directory is missing image.oci.tar: $pkg_dir"
            if [ -f "$pkg_dir/SHA256SUMS" ]; then
                sums_file="$pkg_dir/SHA256SUMS"
            fi
        elif [ -f "$telegram_package" ]; then
            telegram_oci_archive="$telegram_package"
            pkg_dir=$(dirname -- "$telegram_package")
            if [ -f "$pkg_dir/SHA256SUMS" ]; then
                sums_file="$pkg_dir/SHA256SUMS"
            fi
        else
            fail "--telegram-package must be an OCI archive file (image.oci.tar) or a directory holding it"
        fi
        if [ -n "$sums_file" ]; then
            archive_name=$(basename -- "$telegram_oci_archive")
            verify_sha256_entry "$telegram_oci_archive" "$sums_file" "$archive_name" \
                "$sums_file does not list $archive_name" \
                "the Telegram OCI archive checksum does not match $sums_file"
        fi
        if [ -n "${WUWATERM_TELEGRAM_VERSION:-}" ]; then
            telegram_image_version=$telegram_product_release
        else
            telegram_image_version=local-package
        fi
        return 0
    fi
    telegram_image_version=$telegram_product_release
    base="$telegram_product_repo/releases/download/$telegram_product_release"
    sums_file="$tg_state/SHA256SUMS"
    archive_file="$tg_state/image.oci.tar"
    curl -fsSL --max-time 30 "$base/SHA256SUMS" -o "$sums_file" \
        || fail "could not download Telegram SHA256SUMS ($base/SHA256SUMS); refusing an unverified Telegram package"
    expected=$(sums_lookup "$sums_file" image.oci.tar)
    [ -n "$expected" ] || fail "Telegram SHA256SUMS does not list image.oci.tar"
    if recorded_sha=$(recorded_product_asset_sha256 telegram "$telegram_product_release" image.oci.tar); then
        [ "$expected" = "$recorded_sha" ] \
            || fail "Telegram SHA256SUMS digest for image.oci.tar disagrees with contracts/products.json"
    fi
    curl -fsSL --max-time 600 "$base/image.oci.tar" -o "$archive_file" \
        || fail "could not download Telegram OCI archive ($base/image.oci.tar)"
    verify_sha256_entry "$archive_file" "$sums_file" image.oci.tar \
        "Telegram SHA256SUMS does not list image.oci.tar" \
        "the downloaded Telegram image.oci.tar checksum does not match SHA256SUMS"
    telegram_oci_archive=$archive_file
}

wait_for_telegram() {
    wait_until 30 "wuwaterm-telegram did not pass health check; check docker logs wuwaterm-telegram" \
        docker exec wuwaterm-telegram python -B -m wuwaterm_telegram.operations health
}

install_telegram() {
    [ "$with_telegram" = 1 ] || return 0
    preflight_telegram_containers
    tg_root="$code_root/state-telegram"
    tg_state_dir="$tg_root/state"
    tg_env="$tg_root/telegram.env"
    tg_token_file="$tg_root/device.token"
    mkdir -p "$tg_root" "$tg_state_dir"
    chmod 700 "$tg_root" "$tg_state_dir"
    tg_token_reissued=0
    if [ ! -s "$tg_token_file" ]; then
        tg_token_reissued=1
    fi
    issue_device "telegram" "translate,meta" "$tg_token_file"
    tg_device_token=$(cat "$tg_token_file")
    if [ ! -f "$tg_env" ]; then
        write_telegram_http_env "$tg_env" "$tg_device_token"
        printf 'setup: wrote Telegram HTTP-mode env to %s (mode 600).\n' "$tg_env"
    else
        chmod 600 "$tg_env"
        existing_core_token=$(file_value "$tg_env" WUWATERM_CORE_API_TOKEN || true)
        if [ "$tg_token_reissued" = 1 ] || [ "$existing_core_token" != "$tg_device_token" ]; then
            sync_telegram_env_value "$tg_env" WUWATERM_CORE_API_TOKEN "$tg_device_token"
            printf 'setup: updated WUWATERM_CORE_API_TOKEN in %s from %s.\n' "$tg_env" "$tg_token_file"
        else
            printf 'setup: %s already present; keeping it.\n' "$tg_env"
        fi
    fi
    tg_check_bot_token=$(file_value "$tg_env" TELEGRAM_BOT_TOKEN || true)
    [ -n "$tg_check_bot_token" ] || fail "TELEGRAM_BOT_TOKEN is empty in $tg_env"
    tg_check_api_url=$(file_value "$tg_env" WUWATERM_CORE_API_URL || true)
    [ -n "$tg_check_api_url" ] || fail "WUWATERM_CORE_API_URL is empty in $tg_env"
    tg_check_api_token=$(file_value "$tg_env" WUWATERM_CORE_API_TOKEN || true)
    [ -n "$tg_check_api_token" ] || fail "WUWATERM_CORE_API_TOKEN is empty in $tg_env"
    if [ -n "$telegram_oci_archive" ]; then
        load_output=$(docker load -i "$telegram_oci_archive" 2>&1) \
            || fail "could not load Telegram OCI archive $telegram_oci_archive"
        telegram_image=$(printf '%s\n' "$load_output" \
            | sed -n 's/^Loaded image:[[:space:]]*//p' | tail -n 1 | tr -d '\r')
        if [ -z "$telegram_image" ]; then
            telegram_image=$(printf '%s\n' "$load_output" \
                | sed -n 's/^Loaded image ID:[[:space:]]*//p' | tail -n 1 | tr -d '\r')
        fi
        [ -n "$telegram_image" ] \
            || fail "docker load did not report a loaded image reference for $telegram_oci_archive"
        (umask 077; printf '%s\n' "$telegram_image" >"$tg_root/image.ref")
        chmod 600 "$tg_root/image.ref"
        (umask 077; printf '%s\n' "$telegram_image_version" >"$tg_root/image.version")
        chmod 600 "$tg_root/image.version"
    fi
    [ -n "$telegram_image" ] || fail "no Telegram container image resolved"
    if [ -n "$(container_state wuwaterm-telegram)" ]; then
        docker rm -f wuwaterm-telegram >/dev/null 2>&1 \
            || fail "could not replace existing setup.sh-managed wuwaterm-telegram container"
    fi
    docker run -d --name wuwaterm-telegram --restart unless-stopped \
        --network host \
        --label org.wuwaterm.managed-by=setup.sh \
        --env-file "$tg_env" \
        -v "$tg_state_dir:/app/state:rw" \
        --tmpfs /run/wuwaterm-telegram:rw,noexec,nosuid,nodev,size=1m,mode=0700 \
        "$telegram_image" >/dev/null \
        || fail "could not start wuwaterm-telegram"
    wait_for_telegram
    printf 'setup: wuwaterm-telegram is running in HTTP mode against http://127.0.0.1:%s.\n' "$(api_port)"
}

enable_windows() {
    [ "$with_windows" = 1 ] || return 0
    win_token_file="$code_root/state-api/windows-device.token"
    issue_device "windows" "translate,meta" "$win_token_file"
    win_zip=$(recorded_windows_zip_name "$windows_product_release") \
        || win_zip="WuwaTerm-${windows_product_release#v}-windows-x64.zip"
    win_sha=$(recorded_product_asset_sha256 windows "$windows_product_release" "$win_zip" || true)
    win_release_url="$windows_product_repo/releases/tag/$windows_product_release"
    win_download_url="$windows_product_repo/releases/download/$windows_product_release/$win_zip"
    printf '\nsetup: Windows desktop pairing (%s):\n' "$windows_product_release"
    printf 'setup:   release page: %s\n' "$win_release_url"
    printf 'setup:   archive URL:  %s\n' "$win_download_url"
    if [ -n "$win_sha" ]; then
        printf 'setup:   SHA-256:      %s\n' "$win_sha"
    else
        printf 'setup:   checksums:    %s/releases/download/%s/SHA256SUMS\n' \
            "$windows_product_repo" "$windows_product_release"
    fi
    printf 'setup:   device token: %s (mode 0600; copy into Windows Settings -> Connection)\n' "$win_token_file"
    printf 'setup:   Core API:     http://127.0.0.1:%s (expose over HTTPS via your reverse proxy, forwarding Authorization unchanged)\n' "$(api_port)"
}

web_variant() {
    if [ -n "$web_prefix" ]; then
        printf 'prefix'
    else
        printf 'root'
    fi
}

# Print one dotted string field of a JSON document. Exit status says whether
# the field exists, so an empty string stays distinguishable from an absent
# one: a root-path Web bundle records "base_path": "".
manifest_string() {
    python3 - "$1" "$2" <<'PY'
import json
import sys

path, dotted = sys.argv[1], sys.argv[2]
try:
    with open(path, encoding="utf-8") as handle:
        value = json.load(handle)
except (OSError, ValueError):
    raise SystemExit(1)
for part in dotted.split("."):
    if not isinstance(value, dict):
        raise SystemExit(1)
    value = value.get(part)
if not isinstance(value, str):
    raise SystemExit(1)
print(value)
PY
}

sha256_of() {
    sha256sum "$1" | awk '{print $1}'
}

sums_lookup() {
    awk -v name="$2" '$2 == name || $2 == "*" name {print $1}' "$1" | head -n 1
}

verify_sha256_entry() {
    vse_expected=$(sums_lookup "$2" "$3")
    [ -n "$vse_expected" ] || fail "$4"
    vse_actual=$(sha256_of "$1")
    [ "$vse_expected" = "$vse_actual" ] || fail "$5"
}

# The launcher is what makes a directory a Web bundle. A published archive
# extracts to bundle/start.mjs; a plain build output keeps it at the top.
bundle_root() {
    if [ -f "$1/bundle/start.mjs" ]; then
        printf '%s/bundle' "$1"
    elif [ -f "$1/start.mjs" ]; then
        printf '%s' "$1"
    fi
}

# The published manifest records the path prefix the bundle was built for, and
# so does the bundle itself in BUILD-INFO.json. A mismatch would serve assets
# from the wrong location, so refuse the package instead of starting it.
check_web_variant() {
    if recorded=$(manifest_string "$1/BUILD-INFO.json" base_path); then
        :
    elif recorded=$(manifest_string "$2" base_path); then
        :
    else
        return 0
    fi
    [ "$recorded" = "$web_prefix" ] \
        || fail "the Web bundle was built for base path ${recorded:-<root>}, but this install uses ${web_prefix:-<root>}; fetch the $variant package that matches"
}

# Read the identity an installed Web package records for itself. BUILD-INFO.json
# is shipped inside the bundle, so it still names the variant and release after
# state-web/manifest-*.json from an earlier download was replaced or removed.
installed_web_base_path() {
    if recorded=$(manifest_string "$1/BUILD-INFO.json" base_path); then
        printf '%s' "$recorded"
        return 0
    fi
    return 1
}

installed_web_release_tag() {
    if recorded=$(manifest_string "$1/BUILD-INFO.json" tag) && [ -n "$recorded" ]; then
        printf '%s' "$recorded"
        return 0
    fi
    if recorded=$(manifest_string "$1/BUILD-INFO.json" version) && [ -n "$recorded" ]; then
        case "$recorded" in
            v*) printf '%s' "$recorded" ;;
            *) printf 'v%s' "$recorded" ;;
        esac
        return 0
    fi
    return 1
}

# Extract an archive beside the installed package instead of over it. The
# caller validates the candidate through the same bundle_root/
# check_web_variant path as any other package, and commit_web_package swaps it
# in only after that passed, so a truncated archive or a bundle built for
# another prefix leaves the working installation untouched. The archive may
# itself sit inside state-web/package, which is why nothing there is removed
# before the extraction succeeded.
stage_web_archive() {
    swa_archive=$1
    swa_staging=$(mktemp -d "$state/.package-staging.XXXXXX") \
        || fail "could not create a staging directory under $state"
    # resolve_web_package installs one EXIT trap that removes both this staging
    # directory and the temporary download directory on any validation failure.
    tar -xzf "$swa_archive" -C "$swa_staging" \
        || fail "could not extract $swa_archive"
    package_root="$swa_staging"
    staged_package="$swa_staging"
}

# Remove temporary working directories created while resolving a Web package.
cleanup_web_temps() {
    if [ -n "${web_download_dir:-}" ]; then
        rm -rf "$web_download_dir"
        web_download_dir=
    fi
    if [ -n "${swa_staging:-}" ]; then
        rm -rf "$swa_staging"
        swa_staging=
    fi
}

cleanup_web_exit() {
    cleanup_web_temps
    if [ -n "${web_package_backup:-}" ]; then
        printf 'setup: the previous Web package is kept at %s/package\n' "$web_package_backup" >&2
        web_package_backup=
    fi
}

# Move the validated candidate into place. The previous package is moved into
# a fresh unique directory under state-web/ created by mktemp -d, so no
# pre-existing recovery copy (for example one left by an earlier failed run) is
# ever removed before the swap. It is restored if the swap fails; on success it
# is kept until the Web process answers (drop_web_package_backup), which only
# removes the backup created by this run. A downloaded release manifest moves
# into state-web/ only here, after the new package is in place. A pre-existing
# recovery copy is preserved; cleanup_web_temps removes only temporary working
# directories from this run.
commit_web_package() {
    cwp_target="$state/package"
    cwp_prev=
    if [ -e "$cwp_target" ] || [ -L "$cwp_target" ]; then
        cwp_prev=$(mktemp -d "$state/.package-prev.XXXXXX") \
            || fail "could not create a backup directory for the installed Web package"
        if ! mv "$cwp_target" "$cwp_prev/package"; then
            rmdir "$cwp_prev" 2>/dev/null || true
            fail "could not move the installed Web package aside"
        fi
    fi
    if ! mv "$staged_package" "$cwp_target"; then
        if [ -n "$cwp_prev" ] && { [ -e "$cwp_prev/package" ] || [ -L "$cwp_prev/package" ]; }; then
            if mv "$cwp_prev/package" "$cwp_target"; then
                rmdir "$cwp_prev" 2>/dev/null || true
            else
                fail "could not install the new Web package; the previous one is at $cwp_prev/package"
            fi
        fi
        fail "could not install the new Web package"
    fi
    staged_package=
    swa_staging=
    if [ -n "${pending_manifest_source:-}" ]; then
        if ! mv -f "$pending_manifest_source" "$pending_manifest_target"; then
            if [ -n "$cwp_prev" ] && { [ -e "$cwp_prev/package" ] || [ -L "$cwp_prev/package" ]; }; then
                if mv "$cwp_target" "$cwp_prev/package.failed" 2>/dev/null \
                    && mv "$cwp_prev/package" "$cwp_target"; then
                    rm -rf "$cwp_prev/package.failed"
                    rmdir "$cwp_prev" 2>/dev/null || true
                else
                    fail "could not install the validated Web manifest; the previous package is at $cwp_prev/package"
                fi
            else
                rm -rf "$cwp_target"
            fi
            fail "could not install the validated Web manifest"
        fi
        pending_manifest_source=
        pending_manifest_target=
    fi
    cleanup_web_temps
    package_root="$cwp_target"
    web_bundle=$(bundle_root "$package_root")
    if [ -n "$cwp_prev" ]; then
        web_package_backup="$cwp_prev"
    fi
}

drop_web_package_backup() {
    if [ -n "${web_package_backup:-}" ]; then
        rm -rf "$web_package_backup"
        web_package_backup=
    fi
    cleanup_web_temps
    trap - EXIT
}

# The Web product's release line is split by version (docs/web-release.md).
# Up to 0.17.x its releases are vX.Y.Z tags in My-Denia/WuwaTerm-Web; 0.18.0
# and later are web-vX.Y.Z tags in this repository. Both spellings normalize
# to the same numeric version, and the bundle's own tag stays vX.Y.Z, so
# selection compares numbers rather than tag text.
web_version_parts() {
    wvp_text=$1
    case "$wvp_text" in
        web-*) wvp_text=${wvp_text#web-} ;;
    esac
    case "$wvp_text" in
        v*) wvp_text=${wvp_text#v} ;;
        *) return 1 ;;
    esac
    case "$wvp_text" in
        ''|.*|*.|*..*|*[!0-9.]*) return 1 ;;
    esac
    wvp_ifs=$IFS
    IFS=.
    set -- $wvp_text
    IFS=$wvp_ifs
    [ "$#" -eq 3 ] || return 1
    wvp_major=$1
    wvp_minor=$2
    wvp_patch=$3
    for wvp_field in "$wvp_major" "$wvp_minor" "$wvp_patch"; do
        case "$wvp_field" in
            ''|*[!0-9]*) return 1 ;;
            0) ;;
            0*) return 1 ;;
        esac
        [ "${#wvp_field}" -le 9 ] || return 1
    done
}

# The normalized X.Y.Z release number.
web_version_number() {
    web_version_parts "$1" || return 1
    printf '%s.%s.%s\n' "$wvp_major" "$wvp_minor" "$wvp_patch"
}

# True when the release belongs to the web-v* line in this repository: the
# first one was 0.18.0.
web_version_on_core_repo() {
    web_version_parts "$1" || return 1
    [ "$wvp_major" -gt 0 ] || [ "$wvp_minor" -ge 18 ]
}

# True when both tags name the same release numerically. The installed bundle
# records vX.Y.Z while a release tag may be web-vX.Y.Z.
web_version_same() {
    web_version_parts "$1" || return 1
    wvs_major=$wvp_major
    wvs_minor=$wvp_minor
    wvs_patch=$wvp_patch
    web_version_parts "$2" || return 1
    [ "$wvs_major" -eq "$wvp_major" ] && [ "$wvs_minor" -eq "$wvp_minor" ] && [ "$wvs_patch" -eq "$wvp_patch" ]
}

# Resolve an explicit release request to the repository and tag that publish
# it, in web_release_repo and web_release_tag. A pre-0.18.0 web-v* is refused:
# that spelling never existed in the legacy repository.
web_select_release() {
    wsr_requested=$1
    wsr_version=$(web_version_number "$wsr_requested") || return 1
    if web_version_on_core_repo "$wsr_requested"; then
        web_release_tag=web-v$wsr_version
        web_release_repo=$web_core_repo
    else
        case "$wsr_requested" in
            web-*) fail "WuwaTerm-Web $wsr_version was released as v$wsr_version in My-Denia/WuwaTerm-Web, not web-v$wsr_version; pass v$wsr_version or --web-package" ;;
        esac
        web_release_tag=v$wsr_version
        web_release_repo=$web_legacy_repo
    fi
}

# Resolve `latest` to the newest stable web-vX.Y.Z release of this repository,
# in web_product_release. The releases API is paginated newest-first, not
# version-ordered, so a bounded number of pages is read, drafts and
# prereleases are dropped, and the highest number wins. This only runs for a
# real download; an explicit tag, --web-package and a reused installation make
# no request.
web_resolve_latest() {
    wrl_dir=$1
    wrl_page=1
    wrl_pages=0
    wrl_max_pages=5
    while [ "$wrl_page" -le "$wrl_max_pages" ]; do
        wrl_json=$wrl_dir/releases-$wrl_page.json
        wrl_headers=$wrl_dir/releases-$wrl_page.headers
        if ! curl -fsS --max-time 30 -D "$wrl_headers" \
            -H 'Accept: application/vnd.github+json' \
            "$web_core_api/releases?per_page=100&page=$wrl_page" -o "$wrl_json"; then
            if grep -qi -e '^x-ratelimit-remaining:[[:space:]]*0' -e '^retry-after:' \
                -e '^HTTP/[0-9.]*[[:space:]]*429' "$wrl_headers" 2>/dev/null; then
                web_latest_error="the GitHub API rate limit is exhausted, so latest cannot be resolved; pass an explicit version (WUWATERM_WEB_VERSION=vX.Y.Z) or --web-package"
            else
                web_latest_error="could not query $web_core_api/releases for latest; pass an explicit version (WUWATERM_WEB_VERSION=vX.Y.Z) or --web-package"
            fi
            return 1
        fi
        wrl_pages=$wrl_page
        wrl_count=$(python3 - "$wrl_json" <<'PY'
import json
import sys

try:
    with open(sys.argv[1], encoding="utf-8") as stream:
        releases = json.load(stream)
except (OSError, ValueError):
    raise SystemExit(1)
if not isinstance(releases, list):
    raise SystemExit(1)
print(len(releases))
PY
        ) || { web_latest_error="the releases API returned an unreadable response; pass an explicit version (WUWATERM_WEB_VERSION=vX.Y.Z) or --web-package"; return 1; }
        # The Link header is authoritative when present: rel="next" means
        # another page, anything else the last one. Without it, a short page
        # ends the walk (the API pages newest-first, not by version).
        if grep -qi '^link:' "$wrl_headers" 2>/dev/null; then
            grep -qi '^link:.*rel="next"' "$wrl_headers" || break
        else
            [ "$wrl_count" -lt 100 ] && break
        fi
        wrl_page=$((wrl_page + 1))
    done
    web_product_release=$(python3 - "$wrl_dir" "$wrl_pages" <<'PY'
import json
import re
import sys

directory, pages = sys.argv[1], int(sys.argv[2])
stable = re.compile(r"web-v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\Z")
best = None
for page in range(1, pages + 1):
    with open(f"{directory}/releases-{page}.json", encoding="utf-8") as stream:
        releases = json.load(stream)
    for release in releases:
        if not isinstance(release, dict) or release.get("draft") or release.get("prerelease"):
            continue
        match = stable.match(str(release.get("tag_name", "")))
        if match:
            parsed = tuple(int(part) for part in match.groups())
            if parsed >= (0, 18, 0) and (best is None or parsed > best):
                best = parsed
if best is None:
    raise SystemExit(1)
print("web-v%d.%d.%d" % best)
PY
    ) || { web_latest_error="no stable web-vX.Y.Z release was found in $web_core_repo; pass an explicit version (WUWATERM_WEB_VERSION=vX.Y.Z) or --web-package"; return 1; }
}

resolve_web_package() {
    command -v python3 >/dev/null 2>&1 \
        || fail "python3 is required to read the Web package manifest"
    variant=$(web_variant)
    state="$code_root/state-web"
    mkdir -p "$state"
    chmod 700 "$state"
    package_root="$state/package"
    manifest="$state/manifest-$variant.json"
    staged_package=
    pending_manifest_source=
    pending_manifest_target=
    trap 'cleanup_web_exit' EXIT
    case "$web_product_release" in
        latest) ;;
        v[0-9]*|web-v[0-9]*)
            web_select_release "$web_product_release" \
                || fail "WUWATERM_WEB_VERSION must be latest or a tag like $DEFAULT_WEB_VERSION, not: $web_product_release"
            ;;
        *) fail "WUWATERM_WEB_VERSION must be latest or a tag like $DEFAULT_WEB_VERSION, not: $web_product_release" ;;
    esac
    reuse_installed=0
    if [ -z "$web_package" ] && [ -n "$(bundle_root "$package_root")" ]; then
        reuse_installed=1
        installed_bundle=$(bundle_root "$package_root")
        installed_build_info="$installed_bundle/BUILD-INFO.json"
        # A package installed by an earlier run stays usable without network
        # only when it matches this install's prefix variant. Switching
        # variants without --web-package fetches the release package that
        # matches instead of refusing to start the wrong bundle.
        if [ -e "$installed_build_info" ] || [ -L "$installed_build_info" ]; then
            if ! installed_base=$(installed_web_base_path "$installed_bundle"); then
                reuse_installed=0
                printf 'setup: the installed Web package has an unreadable BUILD-INFO.json; fetching the %s package for %s instead of reusing %s.\n' \
                    "$variant" "$web_product_release" "$package_root"
            elif [ "$installed_base" != "$web_prefix" ]; then
                reuse_installed=0
                printf 'setup: the installed Web package was built for base path %s, but this install uses %s; fetching the %s package for %s.\n' \
                    "${installed_base:-<root>}" "${web_prefix:-<root>}" "$variant" "$web_product_release"
            fi
        else
            # Without BUILD-INFO.json the package cannot identify its own build
            # prefix. Compare the prefix stored in web.env and, when exactly one
            # downloaded manifest records a variant, that manifest's base_path;
            # any mismatch refetches the requested variant instead of silently
            # reusing the wrong package.
            if installed_base=$(file_value "$state/web.env" WUWATERM_WEB_BASE_PATH); then
                if [ "$installed_base" != "$web_prefix" ]; then
                    reuse_installed=0
                    printf 'setup: state-web/web.env records base path %s, but this install uses %s; fetching the %s package for %s.\n' \
                        "${installed_base:-<root>}" "${web_prefix:-<root>}" "$variant" "$web_product_release"
                fi
            fi
            installed_manifest_count=0
            installed_only_manifest=
            for installed_manifest in "$state/manifest-root.json" "$state/manifest-prefix.json"; do
                if [ -f "$installed_manifest" ]; then
                    installed_manifest_count=$((installed_manifest_count + 1))
                    installed_only_manifest=$installed_manifest
                fi
            done
            if [ "$installed_manifest_count" -eq 1 ] && [ "$reuse_installed" = 1 ]; then
                if manifest_base=$(manifest_string "$installed_only_manifest" base_path); then
                    if [ "$manifest_base" != "$web_prefix" ]; then
                        reuse_installed=0
                        printf 'setup: %s records base path %s, but this install uses %s; fetching the %s package for %s.\n' \
                            "${installed_only_manifest#"$state/"}" "${manifest_base:-<root>}" "${web_prefix:-<root>}" "$variant" "$web_product_release"
                    fi
                else
                    reuse_installed=0
                    printf 'setup: %s has no readable base_path, but this install uses %s; fetching the %s package for %s.\n' \
                        "${installed_only_manifest#"$state/"}" "${web_prefix:-<root>}" "$variant" "$web_product_release"
                fi
            fi
        fi
        # Without WUWATERM_WEB_VERSION a re-run keeps the installed package
        # offline even when the checkout's recorded default is newer. Naming a
        # release explicitly asks for that release: a different tag or
        # `latest` fetches it instead of silently keeping the old package.
        if [ "$reuse_installed" = 1 ] && [ -n "${WUWATERM_WEB_VERSION:-}" ]; then
            case "$web_product_release" in
                latest)
                    reuse_installed=0
                    printf 'setup: WUWATERM_WEB_VERSION=latest selects the newest Web release; fetching it instead of reusing %s.\n' "$package_root"
                    ;;
                *)
                    installed_tag=$(installed_web_release_tag "$installed_bundle" || true)
                    if ! web_version_same "$installed_tag" "$web_product_release"; then
                        reuse_installed=0
                        printf 'setup: WUWATERM_WEB_VERSION=%s differs from the installed Web package (%s); fetching the requested release.\n' \
                            "$web_product_release" "${installed_tag:-unknown version}"
                    fi
                    ;;
            esac
        fi
    fi
    if [ "$reuse_installed" = 1 ]; then
        printf 'setup: reusing the installed Web package at %s.\n' "$package_root"
    elif [ -n "$web_package" ]; then
        [ -e "$web_package" ] || fail "--web-package path does not exist: $web_package"
        if [ -d "$web_package" ]; then
            package_root=$(CDPATH= cd -- "$web_package" && pwd -P)
            if [ -f "$package_root/manifest-$variant.json" ]; then
                manifest="$package_root/manifest-$variant.json"
            fi
        elif [ -f "$web_package" ]; then
            stage_web_archive "$web_package"
        else
            fail "--web-package must be a directory or a .tar.gz/.tgz archive"
        fi
    else
        # The release tag is split by version: vX.Y.Z in My-Denia/WuwaTerm-Web
        # up to 0.17.x, web-vX.Y.Z here from 0.18.0. A tag pins one release,
        # which is what a recorded products.json tag does; latest is only
        # resolved here, at download time.
        web_download_dir=$(mktemp -d "$state/.package-download.XXXXXX") \
            || fail "could not create a temporary download directory under $state"
        if [ "$web_product_release" = latest ]; then
            web_resolve_latest "$web_download_dir" || fail "$web_latest_error"
            printf 'setup: latest is %s.\n' "$web_product_release"
            web_select_release "$web_product_release" \
                || fail "no usable Web release was found for latest"
        fi
        base="$web_release_repo/releases/download/$web_release_tag"
        download_manifest="$web_download_dir/manifest-$variant.json"
        download_sums="$web_download_dir/SHA256SUMS-$variant"
        manifest="$download_manifest"
        manifest_url="$base/manifest-$variant.json"
        sums_url="$base/SHA256SUMS-$variant"
        if ! curl -fsSL --max-time 30 "$manifest_url" -o "$download_manifest"; then
            fail "no published WuwaTerm-Web package was found ($manifest_url). Download a package from its repository and pass --web-package, or install the Core API and the Web product separately."
        fi
        curl -fsSL --max-time 30 "$sums_url" -o "$download_sums" \
            || fail "the Web release does not publish SHA256SUMS-$variant; refusing an unverified package"
        expected_manifest=$(sums_lookup "$download_sums" "manifest-$variant.json")
        if [ -n "$expected_manifest" ]; then
            [ "$expected_manifest" = "$(sha256_of "$download_manifest")" ] \
                || fail "the Web manifest checksum does not match SHA256SUMS-$variant"
        fi
        # v0.1.0 records the file under archive.name; artifact is the older
        # top-level field and is accepted so an earlier package still works.
        if artifact=$(manifest_string "$manifest" archive.name); then
            :
        elif artifact=$(manifest_string "$manifest" artifact); then
            :
        else
            fail "the Web manifest names no archive (expected archive.name)"
        fi
        case "$artifact" in
            ""|*/*|*..*|.*) fail "the Web manifest names an unsafe artifact file" ;;
        esac
        curl -fsSL --max-time 600 "$base/$artifact" -o "$web_download_dir/$artifact" \
            || fail "could not download the Web package $artifact"
        verify_sha256_entry "$web_download_dir/$artifact" "$download_sums" "$artifact" \
            "SHA256SUMS-$variant does not list $artifact" \
            "the Web package checksum does not match SHA256SUMS-$variant"
        if recorded=$(manifest_string "$manifest" archive.sha256); then
            [ "$recorded" = "$vse_actual" ] \
                || fail "the Web manifest archive digest does not match the downloaded package"
        fi
        stage_web_archive "$web_download_dir/$artifact"
        pending_manifest_source="$download_manifest"
        pending_manifest_target="$state/manifest-$variant.json"
    fi
    web_bundle=$(bundle_root "$package_root")
    [ -n "$web_bundle" ] \
        || fail "the Web package has no start.mjs (expected bundle/start.mjs or start.mjs under $package_root); use the self-host release task of WuwaTerm-Web"
    check_web_variant "$web_bundle" "$manifest"
    # The v0.1.0 manifest records the archive and the build prefix; the start
    # command, port and responses belong to the bundle, so those fields are
    # optional and a package that omits them still installs.
    if web_start=$(manifest_string "$manifest" start); then
        [ -n "$web_start" ] || web_start='node start.mjs'
    else
        web_start='node start.mjs'
    fi
    if web_port=$(manifest_string "$manifest" port); then
        case "$web_port" in
            ''|*[!0-9]*) fail "the Web manifest port must be a number" ;;
        esac
    else
        web_port=3000
    fi
    [ "$web_port" -ge 1 ] && [ "$web_port" -le 65535 ] \
        || fail "the Web manifest port must be 1..65535"
    # Every check above ran on the candidate directory, so the installed
    # package is only replaced once the whole package is known to be usable.
    if [ -n "$staged_package" ]; then
        commit_web_package
    fi
}

# WuwaTerm-Web answers 403 without the edge header that the authenticated
# proxy is required to set, so readiness is an authenticated request: the page
# has to mint a session cookie and /api/pool has to answer 200 with it. Both
# calls read the header from stdin so the secret never appears in argv.
wait_for_web() {
    port=$1
    prefix=$2
    edge=$3
    base="http://127.0.0.1:$port$prefix"
    jar="$code_root/state-web/.probe-cookies.$$"
    tries=0
    while [ "$tries" -lt 60 ]; do
        : >"$jar"
        if printf 'X-WuwaTerm-Edge: %s\n' "$edge" | \
                curl -fsS --max-time 5 -H @- -c "$jar" -o /dev/null \
                    "$base/" 2>/dev/null \
            && printf 'X-WuwaTerm-Edge: %s\n' "$edge" | \
                curl -fsS --max-time 5 -H @- -b "$jar" -o /dev/null \
                    "$base/api/pool" 2>/dev/null; then
            rm -f "$jar"
            return 0
        fi
        tries=$((tries + 1))
        sleep 2
    done
    rm -f "$jar"
    fail "wuwaterm-web did not serve an authenticated page and /api/pool at $base/; check docker logs wuwaterm-web, the edge secret and the Core device credential"
}

# The Web runtime creates its SQLite admission database at
# WUWATERM_LOCAL_DB_PATH, so the host data directory is mounted at that file's
# directory and the container needs no writable path of its own. The default
# sits outside the read-only /app bundle mount because Docker refuses to create
# a mountpoint below a read-only parent ("create mountpoint for /app/data ...
# read-only file system", Docker 29.1.3). An installation whose web.env still
# names /app/data keeps that path and gets its mountpoint created instead.
web_db_dir() {
    db_path=$(file_value "$1" WUWATERM_LOCAL_DB_PATH || true)
    [ -n "$db_path" ] || db_path=/var/lib/wuwaterm-web/pool.sqlite3
    case "$db_path" in
        /*) ;;
        *) fail "WUWATERM_LOCAL_DB_PATH in $1 must be an absolute path: $db_path" ;;
    esac
    case "$db_path" in
        */|*/../*|*/..) fail "WUWATERM_LOCAL_DB_PATH in $1 must name a file below a directory: $db_path" ;;
    esac
    db_dir=$(dirname "$db_path")
    [ "$db_dir" != "/" ] \
        || fail "WUWATERM_LOCAL_DB_PATH in $1 must name a file below a directory: $db_path"
    printf '%s' "$db_dir"
}

# Persist a changed Web origin or URL prefix into an existing
# state-web/web.env with one same-directory mktemp + mv replacement. Only the
# key(s) whose effective value changed are replaced (or appended when absent);
# every other line, including the edge secret, device token, Web auth
# credentials, comments and unrelated settings, is copied through verbatim,
# and the file keeps its original permission mode.
update_web_env_config() {
    uwe_env=$1
    uwe_origin=$2
    uwe_prefix=$3
    if [ -L "$uwe_env" ]; then
        fail "$uwe_env must not be a symlink while updating Web configuration; use a regular file (mode 0600) instead"
    fi
    uwe_current_origin=$(file_value "$uwe_env" WUWATERM_WEB_ORIGIN || true)
    uwe_current_prefix=$(file_value "$uwe_env" WUWATERM_WEB_BASE_PATH || true)
    uwe_update_origin=0
    uwe_update_prefix=0
    [ "$uwe_current_origin" = "$uwe_origin" ] || uwe_update_origin=1
    [ "$uwe_current_prefix" = "$uwe_prefix" ] || uwe_update_prefix=1
    if [ "$uwe_update_origin" = 0 ] && [ "$uwe_update_prefix" = 0 ]; then
        return 0
    fi
    uwe_origin_rhs=$(env_file_rhs "$uwe_origin")
    uwe_prefix_rhs=$(env_file_rhs "$uwe_prefix")
    uwe_mode=$(file_mode "$uwe_env")
    uwe_tmp=$(mktemp "$uwe_env.XXXXXX") \
        || fail "could not create a temporary file beside $uwe_env"
    if ! (umask 077
        WUWATERM_SYNC_ORIGIN="$uwe_origin_rhs" \
        WUWATERM_SYNC_PREFIX="$uwe_prefix_rhs" \
        WUWATERM_SYNC_UPDATE_ORIGIN="$uwe_update_origin" \
        WUWATERM_SYNC_UPDATE_PREFIX="$uwe_update_prefix" \
        awk '
            BEGIN {
                update_origin = ENVIRON["WUWATERM_SYNC_UPDATE_ORIGIN"] == "1"
                update_prefix = ENVIRON["WUWATERM_SYNC_UPDATE_PREFIX"] == "1"
                origin_val = ENVIRON["WUWATERM_SYNC_ORIGIN"]
                prefix_val = ENVIRON["WUWATERM_SYNC_PREFIX"]
                replaced_origin = replaced_prefix = 0
                origin_pat = "^[[:space:]]*(export[[:space:]]+)?" "WUWATERM_WEB_ORIGIN" "[[:space:]]*="
                prefix_pat = "^[[:space:]]*(export[[:space:]]+)?" "WUWATERM_WEB_BASE_PATH" "[[:space:]]*="
            }
            update_origin && $0 ~ origin_pat {
                if (!replaced_origin) {
                    pre = ""
                    if (match($0, /^[[:space:]]*export[[:space:]]+/)) pre = "export "
                    print pre "WUWATERM_WEB_ORIGIN=" origin_val
                    replaced_origin = 1
                }
                next
            }
            update_prefix && $0 ~ prefix_pat {
                if (!replaced_prefix) {
                    pre = ""
                    if (match($0, /^[[:space:]]*export[[:space:]]+/)) pre = "export "
                    print pre "WUWATERM_WEB_BASE_PATH=" prefix_val
                    replaced_prefix = 1
                }
                next
            }
            { print }
            END {
                if (update_origin && !replaced_origin)
                    print "WUWATERM_WEB_ORIGIN=" origin_val
                if (update_prefix && !replaced_prefix)
                    print "WUWATERM_WEB_BASE_PATH=" prefix_val
            }
        ' "$uwe_env" >"$uwe_tmp"); then
        rm -f "$uwe_tmp"
        fail "could not prepare updated $uwe_env"
    fi
    if [ -n "$uwe_mode" ] && [ "$uwe_mode" != "?" ]; then
        chmod "$uwe_mode" "$uwe_tmp" \
            || { rm -f "$uwe_tmp"; fail "could not preserve the mode of $uwe_env"; }
    else
        chmod 600 "$uwe_tmp" \
            || { rm -f "$uwe_tmp"; fail "could not set the mode of $uwe_env"; }
    fi
    mv -f "$uwe_tmp" "$uwe_env" \
        || { rm -f "$uwe_tmp"; fail "could not update $uwe_env"; }
    printf 'setup: updated the Web origin/prefix in %s (kept existing credentials).\n' "$uwe_env"
}

enable_web() {
    [ "$with_web" = 1 ] || return 0
    web_env="$code_root/state-web/web.env"
    data_dir="$code_root/state-web/data"
    mkdir -p "$data_dir"
    chmod 700 "$data_dir"
    if [ -L "$web_env" ]; then
        fail "$web_env must not be a symlink while setup writes Web configuration; use a regular file (mode 0600) instead"
    fi
    if [ ! -f "$web_env" ]; then
        # The runtime accepts 32-128 letters, digits, underscores or hyphens, so
        # a base64 secret with '+' or '/' would be refused at startup.
        edge_secret=$(head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n')
        [ -n "$edge_secret" ] || fail "could not generate a Web edge secret"
        api_device_file="$code_root/state-web/device.token"
        issue_device "web" "translate,meta" "$api_device_file"
        web_token=$(cat "$api_device_file")
        (
            umask 077
            {
                printf 'WUWATERM_RUNTIME_MODE=selfhost\n'
                printf 'WUWATERM_WEB_ORIGIN=%s\n' "$web_origin"
                printf 'WUWATERM_WEB_EDGE_SECRET=%s\n' "$edge_secret"
                printf 'WUWATERM_WEB_BASE_PATH=%s\n' "$web_prefix"
                printf 'WUWATERM_API_BASE_URL=http://127.0.0.1:%s\n' "$(api_port)"
                printf 'WUWATERM_SITE_DEVICE_TOKEN=%s\n' "$web_token"
                printf 'WUWATERM_TRANSLATION_ENABLED=true\n'
                printf 'WUWATERM_LOCAL_DB_PATH=/var/lib/wuwaterm-web/pool.sqlite3\n'
            } >"$web_env"
        )
        chmod 600 "$web_env"
        printf 'setup: wrote Web credentials to %s (mode 600).\n' "$web_env"
    else
        update_web_env_config "$web_env" "$web_origin" "$web_prefix"
    fi
    edge_secret=$(file_value "$web_env" WUWATERM_WEB_EDGE_SECRET || true)
    case "$edge_secret" in
        ''|*[!A-Za-z0-9_-]*)
            fail "WUWATERM_WEB_EDGE_SECRET in $web_env must be 32-128 letters, digits, underscores or hyphens before the Web process will start; change it there and in the reverse proxy." ;;
    esac
    [ "${#edge_secret}" -ge 32 ] && [ "${#edge_secret}" -le 128 ] \
        || fail "WUWATERM_WEB_EDGE_SECRET in $web_env must be 32-128 characters; change it there and in the reverse proxy."
    web_data_dir=$(web_db_dir "$web_env")
    case "$web_data_dir" in
        /app|/app/*)
            # Docker will not create a bind mountpoint below a read-only
            # mount, so a Web database inside /app needs the directory to
            # exist in the extracted bundle before the container starts.
            web_data_target="$web_bundle${web_data_dir#/app}"
            if ! mkdir -p "$web_data_target" 2>/dev/null \
                || [ ! -d "$web_data_target" ]; then
                fail "cannot create $web_data_target so Docker can mount $web_data_dir; set WUWATERM_LOCAL_DB_PATH=/var/lib/wuwaterm-web/pool.sqlite3 in $web_env, or use a Web package directory this account can write"
            fi
            ;;
    esac
    node_image=${WUWATERM_WEB_NODE_IMAGE:-node:24-alpine}
    docker rm -f wuwaterm-web >/dev/null 2>&1 || true
    docker run -d --name wuwaterm-web --restart unless-stopped --network host \
        --env-file "$web_env" -e "PORT=$web_port" \
        -v "$web_bundle:/app:ro" -v "$data_dir:$web_data_dir:rw" \
        -w /app "$node_image" sh -c "$web_start" >/dev/null \
        || fail "could not start the Web workbench"
    (umask 077; printf '%s\n' "$web_port" >"$code_root/state-web/web.port")
    wait_for_web "$web_port" "$web_prefix" "$edge_secret"
    drop_web_package_backup
    printf 'setup: Web workbench is running at http://127.0.0.1:%s%s/ behind your authenticated proxy.\n' "$web_port" "$web_prefix"
}

container_state() {
    docker inspect -f '{{.State.Status}}' "$1" 2>/dev/null || true
}

# A release with an explicit container_name runs as `wuwaterm-telegram`; an
# earlier release without one runs as `<project>-wuwaterm-telegram-1` (such as
# `deploy-wuwaterm-telegram-1` or `wuwaterm-telegram-wuwaterm-telegram-1`).
# Compose labels every one of them with the service name, and a running
# container takes precedence over a leftover stopped one.
standalone_telegram_state() {
    sts_first=$(container_state wuwaterm-telegram)
    if [ "$sts_first" = running ]; then
        printf '%s' running
        return 0
    fi
    sts_ids=$(docker ps -aq --filter label=com.docker.compose.service=wuwaterm-telegram \
        2>/dev/null || true)
    for sts_id in $sts_ids; do
        sts_state=$(container_state "$sts_id")
        if [ "$sts_state" = running ]; then
            printf '%s' running
            return 0
        fi
        if [ -z "$sts_first" ] && [ -n "$sts_state" ]; then
            sts_first=$sts_state
        fi
    done
    if [ -n "$sts_first" ]; then
        printf '%s' "$sts_first"
    fi
    return 0
}

file_mode() {
    stat -c %a "$1" 2>/dev/null || stat -f %Lp "$1" 2>/dev/null || printf '?'
}

# Offline self-check after /readyz passed and the first device token was
# issued: an authenticated meta + exact-lookup round trip proves the
# dictionary path without any model call, and the host-side knowledge file
# check reports whether the companion database is in place. The token
# travels on curl's stdin header pipe (never argv, never printed); the
# examples below read it back from its 0600 file when the operator runs
# them, so no credential material appears in this output.
print_first_use() {
    fu_port=$(api_port)
    printf '\nsetup: first use\n'
    if resolve_knowledge_db_path; then
        if [ "$kb_configured" = 1 ]; then
            if [ -f "$kb_host_path" ]; then
                printf 'setup: self-check: knowledge database ready (%s).\n' "$kb_relpath"
            else
                printf 'setup: warning: knowledge database %s is missing; the API degrades safely to dictionary-only mode until it is built.\n' "$kb_relpath" >&2
            fi
        else
            printf 'setup: knowledge database disabled in .env; dictionary-only mode.\n'
        fi
    fi
    fu_token_file="$code_root/state-api/first-device.token"
    if [ -s "$fu_token_file" ]; then
        fu_token=$(cat "$fu_token_file")
        if printf 'Authorization: Bearer %s\n' "$fu_token" | curl -fsS --max-time 5 -H @- "http://127.0.0.1:$fu_port/v1/meta" >/dev/null 2>&1 \
            && printf 'Authorization: Bearer %s\n' "$fu_token" | curl -fsS --max-time 5 -H @- "http://127.0.0.1:$fu_port/v1/terms?q=%E4%BB%8A%E6%B1%90" >/dev/null 2>&1; then
            printf 'setup: self-check: dictionary lookup answered offline (authenticated meta + terms).\n'
        else
            printf 'setup: warning: the offline self-check lookup did not answer; check docker logs wuwaterm-api.\n' >&2
        fi
        fu_token=
        fu_auth='$(cat state-api/first-device.token)'
    else
        printf 'setup: warning: no first-device token file was issued; issue a device credential before calling the API.\n' >&2
        fu_auth='<device-token>'
    fi
    printf 'setup: try a lookup (no model involved):\n'
    printf 'setup:   curl -sS "http://127.0.0.1:%s/v1/terms?q=%s" -H "Authorization: Bearer %s"\n' "$fu_port" '%E4%BB%8A%E6%B1%90' "$fu_auth"
    printf 'setup: try a sentence translation:\n'
    printf 'setup:   curl -sS http://127.0.0.1:%s/v1/translations -H "Authorization: Bearer %s" -H "Content-Type: application/json" -d %s\n' "$fu_port" "$fu_auth" "'{\"text\":\"今汐装备了声骸\",\"to\":\"en\"}'"
    if [ "$llm_skipped" = 1 ]; then
        printf 'setup: no model is configured, so a sentence translation answers llm_unavailable; add the model settings to .env and re-run setup to enable it. Exact lookup and review already work.\n'
    else
        printf 'setup: note: the first real sentence translation calls the cloud model configured in .env (the provider may charge for it); exact lookups never call a model.\n'
    fi
}

report_status() {
    printf 'WuwaTerm status\n\n'
    api_port_value=$(api_port)
    if [ -f "$code_root/.env" ]; then
        printf 'env:          %s (mode %s)\n' "$code_root/.env" "$(file_mode "$code_root/.env")"
    else
        printf 'env:          missing (%s)\n' "$code_root/.env"
    fi
    if [ -d "$code_root/state-api" ]; then
        printf 'state-api:    %s (mode %s)\n' "$code_root/state-api" "$(file_mode "$code_root/state-api")"
    else
        printf 'state-api:    missing\n'
    fi
    if [ -f "$code_root/data/terms.db" ]; then
        printf 'data:         data/terms.db present (%s bytes)\n' \
            "$(wc -c <"$code_root/data/terms.db" | tr -d ' ')"
    else
        printf 'data:         data/terms.db missing\n'
    fi
    if resolve_knowledge_db_path; then
        if [ "$kb_configured" = 1 ]; then
            if [ -f "$kb_host_path" ]; then
                printf 'knowledge:    %s present (%s bytes, configured)\n' \
                    "$kb_relpath" "$(wc -c <"$kb_host_path" | tr -d ' ')"
            else
                printf 'knowledge:    %s missing (configured)\n' "$kb_relpath"
            fi
        elif [ -f "$code_root/data/knowledge.db" ]; then
            printf 'knowledge:    data/knowledge.db present (%s bytes, disabled)\n' \
                "$(wc -c <"$code_root/data/knowledge.db" | tr -d ' ')"
        else
            printf 'knowledge:    disabled\n'
        fi
    else
        printf 'knowledge:    invalid configuration (%s)\n' "$kb_path_error"
    fi
    api_state=$(container_state wuwaterm-api)
    printf 'api:          %s\n' "${api_state:-not installed}"
    if curl -fsS --max-time 3 "http://127.0.0.1:$api_port_value/readyz" >/dev/null 2>&1; then
        printf 'readiness:    ready (http://127.0.0.1:%s/readyz)\n' "$api_port_value"
        ready=1
    else
        printf 'readiness:    not ready (http://127.0.0.1:%s/readyz)\n' "$api_port_value"
        ready=0
    fi
    if [ -s "$code_root/state-api/first-device.token" ]; then
        token=$(cat "$code_root/state-api/first-device.token")
        # The header travels on stdin so the device token never appears in the
        # process argument list, where any local user could read it via ps.
        meta=$(printf 'Authorization: Bearer %s\n' "$token" | \
            curl -fsS --max-time 5 -H @- \
                "http://127.0.0.1:$api_port_value/v1/meta" 2>/dev/null || true)
        if [ -n "$meta" ]; then
            summary=$(printf '%s' "$meta" | python3 -c '
import json, sys
d = json.load(sys.stdin)
print(
    "schema=" + str(d.get("schema_version")),
    "game=" + str(d.get("source_game_version")),
    "source=" + str(d.get("source_commit"))[:12],
    "terms=" + str(d.get("term_count")),
)
' 2>/dev/null || true)
            printf 'data version: %s\n' "${summary:-unavailable}"
        else
            printf 'data version: could not be read (run --check after the API is ready)\n'
        fi
    fi
    product_state=$(standalone_telegram_state)
    if [ -n "$product_state" ]; then
        printf 'telegram:     %s (standalone product)\n' "$product_state"
    else
        printf 'telegram:     not installed (standalone product)\n'
    fi
    if [ -f "$code_root/state-web/web.env" ]; then
        web_state=$(container_state wuwaterm-web)
        printf 'web:          %s\n' "${web_state:-not running}"
        web_port_value=$(cat "$code_root/state-web/web.port" 2>/dev/null || true)
        [ -n "$web_port_value" ] || web_port_value=3000
        web_prefix_value=$(file_value "$code_root/state-web/web.env" WUWATERM_WEB_BASE_PATH || true)
        web_edge_value=$(file_value "$code_root/state-web/web.env" WUWATERM_WEB_EDGE_SECRET || true)
        # The page is edge-gated: a bare GET would report 403 on a healthy
        # service, so the probe carries the header from stdin.
        if [ -n "$web_edge_value" ] \
            && printf 'X-WuwaTerm-Edge: %s\n' "$web_edge_value" | \
                curl -fsS --max-time 3 -H @- -o /dev/null \
                    "http://127.0.0.1:$web_port_value$web_prefix_value/" 2>/dev/null; then
            printf 'web health:   ready (http://127.0.0.1:%s%s/)\n' \
                "$web_port_value" "$web_prefix_value"
        else
            printf 'web health:   not ready (http://127.0.0.1:%s%s/)\n' \
                "$web_port_value" "$web_prefix_value"
        fi
    else
        printf 'web:          not configured\n'
    fi
    if [ -s "$code_root/state-api/windows-device.token" ]; then
        printf 'windows:      token ready (%s, mode %s)\n' \
            "$code_root/state-api/windows-device.token" \
            "$(file_mode "$code_root/state-api/windows-device.token")"
    else
        printf 'windows:      not configured\n'
    fi
    if [ "$check_strict" = 1 ] && [ "${ready:-0}" != 1 ]; then
        return 1
    fi
    return 0
}

if [ "$mode" = status ]; then
    command -v docker >/dev/null 2>&1 \
        || printf 'setup: warning: docker is not available; container states are unknown.\n' >&2
    report_status
    exit $?
fi

require_docker
if [ -z "$image_tag" ]; then
    version=$(declared_version)
    [ -n "$version" ] || fail "cannot read the declared version from pyproject.toml"
    image_tag="v$version"
fi
case "$image_tag" in
    *[!A-Za-z0-9._-]*) fail "--image-tag contains characters Compose cannot use: $image_tag" ;;
esac

ensure_layout
validate_config
# Resolve the Telegram containers/package and the Web package before the data
# build: an incompatible version, conflicting container, missing package, or
# wrong path should stop the install instead of surfacing after a gigabyte of
# upstream data was fetched.
preflight_telegram_containers
resolve_telegram_package
if [ "$with_web" = 1 ]; then
    resolve_web_package
fi
build_data
start_api
ensure_api_device
install_telegram
enable_web
enable_windows
print_first_use

printf '\nsetup: done.\n'
report_status
