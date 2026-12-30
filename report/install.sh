#!/usr/bin/env bash
# Install the run reporter and, if a licence key is given, enrol this machine.
#
# Reporting is optional. Without a licence key nothing is ever sent, and
# setup.sh and the monthly updater work exactly the same.
#
#   VW_LICENCE_KEY    licence key (otherwise asked for when run interactively)
#   VW_MACHINE_LABEL  name shown for this machine (otherwise asked for)

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DEST="$HOME/.local/share/vw-setup"

# On macOS /usr/bin/python3 is a stub until the command line tools are
# installed, and running it opens an install dialog. Do not trigger that here.
if [[ "$OSTYPE" == "darwin"* ]] && ! xcode-select -p >/dev/null 2>&1 \
    && [[ "$(command -v python3 || true)" == "/usr/bin/python3" ]]; then
    echo "Reporting skipped: the command line tools are not installed yet."
    exit 0
fi
if ! python3 -c 'import sys; sys.exit(sys.version_info < (3, 8))' 2>/dev/null; then
    echo "Reporting skipped: it needs python3 3.8 or newer."
    exit 0
fi

mkdir -p "$DEST"
# A link here belongs to the self-updating install: copying would write through
# it into the installed release.
if [[ ! -L "$DEST/vwreport.py" ]]; then
    cp "$SCRIPT_DIR/vwreport.py" "$DEST/vwreport.py"
    chmod 755 "$DEST/vwreport.py"
fi

if python3 "$DEST/vwreport.py" status >/dev/null 2>&1; then
    echo "Reporting: this machine is already enrolled."
    exit 0
fi

key="${VW_LICENCE_KEY:-}"
if [[ -z "$key" && -t 0 ]]; then
    echo "Reporting is optional. With a licence key this machine sends the result"
    echo "of its setup and update runs to the person who issued the key, and its"
    echo "monthly updater may install new signed versions of itself from them."
    read -rsp "Licence key (leave empty to skip): " key
    echo
fi
if [[ -z "$key" ]]; then
    echo "No licence key: nothing will be reported."
    exit 0
fi

label="${VW_MACHINE_LABEL:-}"
if [[ -z "$label" && -t 0 ]]; then
    default_label="$(hostname -s 2>/dev/null || hostname)"
    read -rp "Name for this machine [$default_label]: " label
    label="${label:-$default_label}"
fi

# The key goes through the environment, never the command line, so it does
# not show up in the process list.
VW_LICENCE_KEY="$key" python3 "$DEST/vwreport.py" enrol --label "$label" \
    || echo "Continuing without reporting."
