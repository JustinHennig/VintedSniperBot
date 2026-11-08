#!/bin/bash
# Auto-updater for the Raspberry Pi: pulls new commits from GitHub and restarts
# the bot. Run every 5 minutes by vintedbot-update.timer (see deploy/).
#
# The deployment folder is treated as read-only: local edits to tracked files
# are overwritten. config.json, credentials.json, data/ and logs/ are
# gitignored and therefore never touched.
#
# Wrapped in a function that is read completely before it runs, because
# "git reset" may replace this very file while it executes.
main() {
    set -euo pipefail
    cd "$(dirname "$0")/.."

    git fetch --quiet origin main
    local current remote
    current=$(git rev-parse HEAD)
    remote=$(git rev-parse origin/main)
    if [ "$current" = "$remote" ]; then
        exit 0
    fi

    echo "$(date '+%F %T'): Update ${current:0:7} -> ${remote:0:7}"
    local requirements_changed=0
    git diff --quiet "$current" "$remote" -- requirements.txt || requirements_changed=1

    git reset --quiet --hard origin/main
    if [ "$requirements_changed" = 1 ]; then
        echo "requirements.txt changed — installing packages"
        .venv/bin/pip install --quiet -r requirements.txt
    fi

    sudo systemctl restart vintedbot
    echo "$(date '+%F %T'): Bot restarted on $(git log --oneline -1)"
    exit 0
}
main "$@"
