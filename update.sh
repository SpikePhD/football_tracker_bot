#!/bin/bash
# update.sh — the one script that deploys new bot code on the Raspberry Pi.
#
# Every update path calls this script: the cron job (auto_update.sh), !update,
# and the dashboard's managed update service (scripts/managed_update.sh).
#
# What it does, in order:
#   1. Takes a lock so two updates can never run at the same time.
#   2. Refuses to run if tracked files were edited on the Pi (nothing is stashed
#      or thrown away; commit or revert those edits first).
#   3. Fetches origin/$GIT_BRANCH and stops early if there is nothing new.
#   4. Moves the checkout to the new commit, reinstalls requirements if they
#      changed, and creates any missing bot_memory/ defaults.
#   5. Runs the test suite. If it fails, the old commit is restored and the
#      running bot is left untouched.
#   6. Restarts the service(s) and checks they stay up. If the bot does not stay
#      up, the old commit is restored and the bot is restarted on it.
#
# Usage: bash update.sh
# Environment switches:
#   SKIP_TESTS=1         deploy without running the test suite (emergencies only)
#   FORCE_RESTART=1      restart the bot even when there is no new commit
#   RESTART_DASHBOARD=1  also restart DASHBOARD_SERVICE_NAME (managed updates)
#   SKIP_SERVICE_RESTART=1  update files only; the caller restarts the services
#   FORCE_RETRY=1        retry a commit that was rolled back before
#
# Exit codes: 0 success or already up to date, 1 failed (old commit restored),
#             75 another update is already running.

set -Eeuo pipefail

BOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$BOT_DIR"

log() {
    echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*"
}

# --- Deployment settings -----------------------------------------------------
if [ ! -f .env.deploy ]; then
    log "WARNING: .env.deploy not found — creating it from .env.deploy.example"
    cp .env.deploy.example .env.deploy
fi
load_env_file_safely() {
    local env_file="$1"
    local tmp_file
    tmp_file="$(mktemp)"
    # Strip a UTF-8 BOM from the first line (files edited on Windows), then source.
    sed '1s/^\xEF\xBB\xBF//' "$env_file" > "$tmp_file"
    # shellcheck disable=SC1090
    source "$tmp_file"
    rm -f "$tmp_file"
}
load_env_file_safely .env.deploy

: "${SERVICE_NAME:?SERVICE_NAME must be set in .env.deploy}"
: "${GIT_BRANCH:=main}"
: "${DASHBOARD_SERVICE_NAME:=marco_van_botten_dashboard}"

VENV_PYTHON="$BOT_DIR/.venv/bin/python"
VENV_PIP="$BOT_DIR/.venv/bin/pip"
HEALTH_FIRST_CHECK_SEC="${HEALTH_FIRST_CHECK_SEC:-5}"
HEALTH_SETTLE_SEC="${HEALTH_SETTLE_SEC:-20}"

# --- 1. Lock -------------------------------------------------------------------
LOCK_FILE="$BOT_DIR/.update.lock"
exec 9>"$LOCK_FILE"
if ! flock -n 9; then
    log "Another update is already running. Skipping this one."
    exit 75
fi

# Secrets must never be readable by other local users.
if [ -f .env ]; then
    chmod 600 .env
fi

# --- 2. Refuse to overwrite edits made on the Pi --------------------------------
# Permission-only changes (chmod +x on the Pi) do not count as edits.
LOCAL_EDITS="$(git -c core.fileMode=false status --porcelain --untracked-files=no)"
if [ -n "$LOCAL_EDITS" ]; then
    log "ERROR: tracked files were changed on this machine. Nothing was updated."
    log "Commit and push them, or undo them with 'git checkout -- <file>', then retry:"
    echo "$LOCAL_EDITS"
    exit 1
fi

# --- 3. Fetch --------------------------------------------------------------------
log "Fetching origin/$GIT_BRANCH..."
git fetch --quiet origin "$GIT_BRANCH"

OLD_SHA="$(git rev-parse HEAD)"
NEW_SHA="$(git rev-parse "origin/$GIT_BRANCH")"

restart_services() {
    if [ "${SKIP_SERVICE_RESTART:-0}" = "1" ]; then
        log "Leaving service restarts to the caller."
        return 0
    fi
    log "Restarting $SERVICE_NAME..."
    sudo systemctl restart "$SERVICE_NAME"
    if [ "${RESTART_DASHBOARD:-0}" = "1" ]; then
        log "Restarting $DASHBOARD_SERVICE_NAME..."
        sudo systemctl restart "$DASHBOARD_SERVICE_NAME"
    fi
}

# The bot counts as healthy when it is active a few seconds after the restart
# and has not restarted again (crash loop) by the end of the settle period.
bot_stays_up() {
    sleep "$HEALTH_FIRST_CHECK_SEC"
    systemctl is-active --quiet "$SERVICE_NAME" || return 1
    local first_start
    first_start="$(systemctl show -p ActiveEnterTimestampMonotonic --value "$SERVICE_NAME")"
    sleep "$HEALTH_SETTLE_SEC"
    systemctl is-active --quiet "$SERVICE_NAME" || return 1
    [ "$(systemctl show -p ActiveEnterTimestampMonotonic --value "$SERVICE_NAME")" = "$first_start" ]
}

if [ "$OLD_SHA" = "$NEW_SHA" ]; then
    log "Already up to date at ${OLD_SHA:0:7}."
    if [ "${FORCE_RESTART:-0}" = "1" ]; then
        restart_services
    fi
    exit 0
fi

# A commit that already failed the tests or crashed the bot is not retried every
# 15 minutes; push a fix (new commit) or run with FORCE_RETRY=1.
REJECTED_FILE="$BOT_DIR/.update_rejected"
if [ -f "$REJECTED_FILE" ] && [ "$(cat "$REJECTED_FILE")" = "$NEW_SHA" ] && [ "${FORCE_RETRY:-0}" != "1" ]; then
    log "Skipping ${NEW_SHA:0:7}: it was rolled back before. Push a fix or run with FORCE_RETRY=1."
    exit 1
fi

log "Updating ${OLD_SHA:0:7} -> ${NEW_SHA:0:7}:"
git log --oneline "$OLD_SHA..$NEW_SHA" | head -20 || true

# Commits that exist only on this machine (for example merge commits left by an
# older update.sh) are reported before the checkout moves past them.
LOCAL_ONLY="$(git log --oneline "$NEW_SHA..$OLD_SHA" || true)"
if [ -n "$LOCAL_ONLY" ]; then
    log "WARNING: these local-only commits will no longer be checked out (still reachable via 'git reflog'):"
    echo "$LOCAL_ONLY"
fi

# --- 4. Install the new code -------------------------------------------------------
install_requirements_if_changed() {
    local from="$1" to="$2"
    if ! git diff --quiet "$from" "$to" -- requirements.txt; then
        log "requirements.txt changed. Installing dependencies..."
        "$VENV_PIP" install --quiet -r requirements.txt
    fi
}

ensure_runtime_defaults() {
    if [ ! -f config.json ]; then
        log "config.json missing — creating it from config.example.json"
        cp config.example.json config.json
    fi
    mkdir -p bot_memory/logs bot_memory/log_exports
    # Add new default files here as the bot grows. Existing files are never overwritten.
    [ -f bot_memory/state.json ] || echo '{"mode": "verbose"}' > bot_memory/state.json
    [ -f bot_memory/goodmorning.json ] || \
        echo '{"enabled": true, "hour": 6, "minute": 30, "timezone": "Europe/Rome"}' > bot_memory/goodmorning.json
    [ -f bot_memory/tennis_state.json ] || echo '{"version": 2, "matches": {}}' > bot_memory/tennis_state.json
    [ -f bot_memory/roster_lookup_state.json ] || \
        echo '{"version": 1, "unsupported": {}}' > bot_memory/roster_lookup_state.json
}

rollback() {
    local reason="$1"
    log "ROLLBACK: $reason. Restoring ${OLD_SHA:0:7}."
    git reset --quiet --hard "$OLD_SHA"
    install_requirements_if_changed "$NEW_SHA" "$OLD_SHA" || log "WARNING: reinstalling the old requirements failed."
    echo "$NEW_SHA" > "$REJECTED_FILE"
}

git reset --quiet --hard "$NEW_SHA"

if ! install_requirements_if_changed "$OLD_SHA" "$NEW_SHA"; then
    rollback "installing requirements failed"
    exit 1
fi
ensure_runtime_defaults

# --- 5. Test gate --------------------------------------------------------------------
if [ "${SKIP_TESTS:-0}" = "1" ]; then
    log "WARNING: SKIP_TESTS=1 — deploying without running the test suite."
else
    log "Running the test suite..."
    # Tests use the committed config.json only, never this host's config.local.json.
    if ! BOT_IGNORE_LOCAL_CONFIG=1 "$VENV_PYTHON" -m unittest discover -s tests -p "test_*.py" > "$BOT_DIR/bot_memory/logs/update_tests.log" 2>&1; then
        tail -n 30 "$BOT_DIR/bot_memory/logs/update_tests.log" || true
        rollback "tests failed on ${NEW_SHA:0:7} (full output: bot_memory/logs/update_tests.log)"
        log "The running bot was not restarted."
        exit 1
    fi
    log "Tests passed."
fi
rm -f "$REJECTED_FILE"

# --- 6. Restart and check -------------------------------------------------------------
if [ "${SKIP_SERVICE_RESTART:-0}" = "1" ]; then
    log "Update to ${NEW_SHA:0:7} installed; the caller restarts the services."
    exit 0
fi

if ! restart_services || { log "Checking that $SERVICE_NAME stays up..."; ! bot_stays_up; }; then
    rollback "$SERVICE_NAME did not restart and stay up on ${NEW_SHA:0:7}"
    restart_services || true
    if bot_stays_up; then
        log "Bot is running again on ${OLD_SHA:0:7}."
    else
        log "ERROR: bot is not healthy on ${OLD_SHA:0:7} either. Check 'journalctl -u $SERVICE_NAME'."
    fi
    log "Automatic updates skip ${NEW_SHA:0:7} until a new commit is pushed (or FORCE_RETRY=1)."
    exit 1
fi

log "Update to ${NEW_SHA:0:7} complete."
