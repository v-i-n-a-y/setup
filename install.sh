#!/usr/bin/env bash
# One-command install: fetch this repo and run setup.sh.
#
#   bash <(curl -fsSL https://raw.githubusercontent.com/v-i-n-a-y/setup/main/install.sh)
#
#   SETUP_DIR         where the repo goes (default ~/setup)
#   VW_LICENCE_KEY    optional licence key for reporting (see README)
#   VW_MACHINE_LABEL  optional name for this machine

set -euo pipefail

REPO="https://github.com/v-i-n-a-y/setup.git"
DEST="${SETUP_DIR:-$HOME/setup}"

if ! command -v git >/dev/null 2>&1 || { [[ "$OSTYPE" == "darwin"* ]] && ! xcode-select -p >/dev/null 2>&1; }; then
    if [[ "$OSTYPE" == "darwin"* ]]; then
        # git on a fresh Mac is a stub until the command line tools exist.
        echo "Installing the Xcode command line tools (a dialog opens; confirm it)..."
        xcode-select --install 2>/dev/null || true
        until xcode-select -p >/dev/null 2>&1; do sleep 5; done
    elif command -v apt-get >/dev/null 2>&1; then
        sudo apt-get update
        sudo apt-get install -y git
    else
        echo "git is needed and could not be installed automatically." >&2
        exit 1
    fi
fi

if [[ -d "$DEST/.git" ]]; then
    echo "Updating $DEST..."
    git -C "$DEST" pull --ff-only
elif [[ -e "$DEST" ]]; then
    echo "$DEST exists and is not a checkout of this repo. Move it or set SETUP_DIR." >&2
    exit 1
else
    git clone "$REPO" "$DEST"
fi

# When piped from curl, stdin is the script itself; give setup.sh the terminal
# so it can ask its questions.
if [[ ! -t 0 ]] && (: < /dev/tty) 2>/dev/null; then
    exec "$DEST/setup.sh" < /dev/tty
fi
exec "$DEST/setup.sh"
