#!/bin/bash
# Auto-updater for the Raspberry Pi: pulls new commits from GitHub and restarts
# the bot. Run every 5 minutes by vintedbot-update.timer (see deploy/).
#
# The deployment folder is treated as read-only: local edits to tracked files
# are overwritten. config.json, credentials.json, data/ and logs/ are
# gitignored and therefore never touched.
#
# The last commit that was fully deployed (packages installed AND bot
# restarted) is stored in data/deployed_commit. Comparing against that file
# instead of HEAD means a failed pip install or restart is simply retried on
# the next run — after "git reset" HEAD already equals origin/main, so a
# HEAD-based check would never finish that update.
#
# Wrapped in a function that is read completely before it runs, because
# "git reset" may replace this very file while it executes.
main() {
    set -euo pipefail
    cd "$(dirname "$0")/.."

    local state=data/deployed_commit
    # No state file yet (first run of this script version): the checked-out
    # commit is the one running, as the previous updater restarted the bot.
    # Written before anything else, so even a failure of this very first
    # update is retried.
    if [ ! -s "$state" ]; then
        mkdir -p data
        git rev-parse HEAD > "$state"
    fi

    git fetch --quiet origin main
    local remote deployed
    remote=$(git rev-parse origin/main)
    deployed=$(cat "$state")
    if [ "$remote" = "$deployed" ]; then
        exit 0
    fi

    echo "$(date '+%F %T'): Update ${deployed:0:7} -> ${remote:0:7}"
    git reset --quiet --hard origin/main

    # Also reinstalls if the diff fails (e.g. deployed commit unknown) — pip is idempotent
    if ! git diff --quiet "$deployed" "$remote" -- requirements.txt 2>/dev/null; then
        echo "requirements.txt changed — installing packages"
        .venv/bin/pip install --quiet -r requirements.txt
    fi

    # Broken code must not replace the running bot: the old process keeps
    # running (its code is already loaded) and the update is retried next run.
    if ! .venv/bin/python selftest.py; then
        echo "$(date '+%F %T'): selftest failed — bot not restarted"
        exit 1
    fi

    sudo systemctl restart vintedbot
    mkdir -p data
    echo "$remote" > "$state"
    echo "$(date '+%F %T'): Bot restarted on $(git log --oneline -1)"
    exit 0
}
main "$@"
