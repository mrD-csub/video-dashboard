#!/bin/sh
# Install (or reinstall after a code change) the launchd agent that runs the dashboard on this Mac.
set -e
cd "$(dirname "$0")"
if [ ! -d VideoDashboard.app ]; then
  # A tiny applet gives the server an app identity, so macOS Local Network privacy lets it reach the VLAN
  # (bare python3 under launchd gets "No route to host"). Built only when missing: a rebuild changes the
  # signature, and macOS may then treat it as a new app.
  osacompile -o VideoDashboard.app -e 'do shell script "cd \"$HOME/video-dashboard\" && exec /opt/homebrew/bin/python3 -u server.py >> \"$HOME/Library/Logs/video-dashboard.log\" 2>&1"'
  P=VideoDashboard.app/Contents/Info.plist
  /usr/libexec/PlistBuddy -c 'Add :LSUIElement bool true' -c 'Add :CFBundleIdentifier string com.doretech.video-dashboard' \
    -c 'Add :NSLocalNetworkUsageDescription string "Finds NDI sources and polls video devices on VLAN 10."' \
    -c 'Add :NSBonjourServices array' -c 'Add :NSBonjourServices:0 string _ndi._tcp' \
    -c 'Add :NSBonjourServices:1 string _birddog._tcp' -c 'Add :NSBonjourServices:2 string _http._tcp' "$P"
  codesign --force --deep -s - VideoDashboard.app
fi
PLIST=~/Library/LaunchAgents/com.doretech.video-dashboard.plist
cp com.doretech.video-dashboard.plist "$PLIST"
launchctl bootout gui/$(id -u)/com.doretech.video-dashboard 2>/dev/null || true
sleep 2  # bootstrap fails with error 5 while the old job is still being torn down
launchctl bootstrap gui/$(id -u) "$PLIST"
sleep 2
launchctl print gui/$(id -u)/com.doretech.video-dashboard | grep -E "state|pid" | head -2
