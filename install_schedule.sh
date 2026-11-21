#!/bin/zsh
# Runs the sitemap check every day at 09:45 (and once when you log in), on this Mac.
# Install: ./install_schedule.sh      Remove: ./install_schedule.sh remove
DIR="$(cd "$(dirname "$0")" && pwd)"; LABEL="local.sitemap-submitter"; P="$HOME/Library/LaunchAgents/$LABEL.plist"
PY="$(command -v python3)"
launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null && sleep 1
if [[ "${1:-}" == "remove" ]]; then rm -f "$P"; echo "Daily sitemap check removed."; exit 0; fi
[[ -z "$PY" ]] && { echo "python3 not found"; exit 1; }
mkdir -p "$HOME/Library/LaunchAgents" "$DIR/data"
cat > "$P" <<PL
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
<key>Label</key><string>$LABEL</string>
<key>ProgramArguments</key><array><string>$PY</string><string>$DIR/sitemap_submitter.py</string><string>run</string></array>
<key>WorkingDirectory</key><string>$DIR</string>
<key>StartCalendarInterval</key><dict><key>Hour</key><integer>9</integer><key>Minute</key><integer>45</integer></dict>
<key>StandardOutPath</key><string>$DIR/data/schedule.log</string>
<key>StandardErrorPath</key><string>$DIR/data/schedule.log</string>
</dict></plist>
PL
launchctl bootstrap "gui/$(id -u)" "$P" && echo "Daily sitemap check scheduled for 09:45. Reports: $DIR/data/reports"
