#!/usr/bin/env bash
# Install the generated update.sh into ~/.local/bin and schedule it monthly:
# with launchd on macOS (which makes up for a run missed while the Mac was
# asleep or off), with cron elsewhere.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
INSTALL_DIR="$HOME/.local/bin"
CONFIG_DIR="$HOME/.config/crontab-updater"
CRON_JOB="0 2 1 * * $INSTALL_DIR/update.sh"

mkdir -p "$INSTALL_DIR" "$CONFIG_DIR"

python3 "$SCRIPT_DIR/generate.py"

touch "$HOME/update.log"

# Optional: install the run reporter and enrol with a licence key. Without a
# key the updater still runs; it just reports to nobody.
"$SCRIPT_DIR/../report/install.sh" || echo "Reporter not installed; updates still run."

# Install update.sh so that it can keep itself current (update/vwupdate.py).
# Without python3 3.8 it is installed as a plain file and never changes itself.
if python3 -c 'import sys; sys.exit(sys.version_info < (3, 8))' 2>/dev/null \
    && python3 "$SCRIPT_DIR/../update/vwupdate.py" install --steps "$SCRIPT_DIR/steps.json"; then
    rm -f "$SCRIPT_DIR/update.sh"
else
    mv -f "$SCRIPT_DIR/update.sh" "$INSTALL_DIR/update.sh"  # generate.py already chmods it 0755
fi
rm -f "$SCRIPT_DIR/steps.json"

EXISTING="$(crontab -l 2>/dev/null || true)"
REMAINING="$(echo "$EXISTING" | grep -v '/update.sh$' || true)"

backup_crontab() {  # keep it out of $HOME
    echo "$EXISTING" > "$CONFIG_DIR/crontab.backup.$(date +%Y%m%d%H%M%S)"
}

install_launchd() {
    local label="com.vinay.monthly-update" domain plist stamp i
    domain="gui/$(id -u)"
    plist="$HOME/Library/LaunchAgents/$label.plist"
    stamp="$HOME/.local/state/vw-setup/last-update"
    mkdir -p "$(dirname "$plist")" "$(dirname "$stamp")"

    # Count this month as done, so installing does not start an update run:
    # the first one is on the 1st of next month, or as soon after as possible.
    [[ -f "$stamp" ]] || date +%Y-%m > "$stamp"

    # Checked daily and at login; update.sh --if-due runs once a month.
    cat > "$plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key><string>$label</string>
    <key>ProgramArguments</key>
    <array>
        <string>/usr/bin/caffeinate</string>
        <string>-i</string>
        <string>/bin/bash</string>
        <string>$INSTALL_DIR/update.sh</string>
        <string>--if-due</string>
    </array>
    <key>StartCalendarInterval</key>
    <dict><key>Hour</key><integer>2</integer><key>Minute</key><integer>0</integer></dict>
    <key>RunAtLoad</key><true/>
    <key>StandardOutPath</key><string>$HOME/update.log</string>
    <key>StandardErrorPath</key><string>$HOME/update.log</string>
</dict>
</plist>
PLIST

    launchctl bootout "$domain/$label" 2>/dev/null || true
    for i in 1 2 3 4 5; do  # bootout can take a moment to finish
        if launchctl bootstrap "$domain" "$plist" 2>/dev/null; then
            echo "Scheduled: monthly, or when the Mac is next awake and online."
            break
        fi
        [[ $i -eq 5 ]] && echo "Scheduled from the next login (no desktop session to load it into now)."
        sleep 1
    done

    # Earlier versions used cron, which skips a month if the Mac is asleep.
    if [[ "$REMAINING" != "$EXISTING" ]]; then
        backup_crontab
        if [[ -n "$REMAINING" ]]; then echo "$REMAINING" | crontab -; else crontab -r; fi
        echo "Removed the old cron job."
    fi
}

install_cron() {
    if echo "$EXISTING" | grep -Fxq "$CRON_JOB"; then
        echo "Cron job already configured."
    else
        backup_crontab
        echo "Adding cron job: $CRON_JOB"
        # Any earlier updater entry (an old path or schedule) is dropped, so
        # changing the schedule does not leave a duplicate job behind.
        { [[ -n "$REMAINING" ]] && echo "$REMAINING"; echo "$CRON_JOB"; } | crontab -
    fi
    echo "Done. Current crontab:"
    crontab -l
}

# macOS and App Store updates need an administrator (on Apple silicon an
# owner's password), so an unattended script cannot install them; Apple's own
# automatic updates can. Say so if they are off.
check_apple_updates() {
    local off=0
    if [[ "$(defaults read /Library/Preferences/com.apple.SoftwareUpdate AutomaticallyInstallMacOSUpdates 2>/dev/null)" != 1 ]]; then
        echo "Turn on macOS updates: System Settings > General > Software Update > Automatic Updates."
        off=1
    fi
    if [[ "$(defaults read /Library/Preferences/com.apple.commerce AutoUpdate 2>/dev/null)" != 1 ]]; then
        echo "Turn on app updates: App Store > Settings > Automatic Updates."
        off=1
    fi
    [[ $off -eq 1 ]] || echo "macOS and App Store updates: installed automatically by Apple."
}

if [[ "$OSTYPE" == "darwin"* ]]; then
    install_launchd
    check_apple_updates
else
    install_cron
fi
