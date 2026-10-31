#!/bin/sh
# Push the video dashboard to the MC Pi and restart it. The Pi's config.json, secrets.json and state.json are
# left alone; on the first deploy, config.pi.json becomes its config.json. Restarting needs the sudoers rule that
# pi-setup.sh installs; until then the script says what's missing.
set -e
HOST=${1:-tonic@192.168.2.190}
cd "$(dirname "$0")"
ssh "$HOST" 'mkdir -p ~/video-dashboard/static'
scp -q server.py mdns.py devices.py add_secret.py config.pi.json video-dashboard.service pi-setup.sh README.md "$HOST":video-dashboard/
scp -q static/index.html "$HOST":video-dashboard/static/
ssh "$HOST" '
cd ~/video-dashboard
[ -f config.json ] || { cp config.pi.json config.json; echo "first deploy: config.json created from config.pi.json"; }
[ -f secrets.json ] || echo "no secrets.json yet: run  python3 ~/video-dashboard/add_secret.py magewell 192.168.1.163 Admin  on the Pi"
if [ ! -f /etc/systemd/system/video-dashboard.service ]; then
  echo "service not installed yet: run  sudo sh ~/video-dashboard/pi-setup.sh <usb-nic>  on the Pi"
  exit 0
fi
if ! cmp -s video-dashboard.service /etc/systemd/system/video-dashboard.service; then
  echo "video-dashboard.service changed. Install it on the Pi with:"
  echo "  sudo cp ~/video-dashboard/video-dashboard.service /etc/systemd/system/ && sudo systemctl daemon-reload"
fi
sudo -n /usr/bin/systemctl restart video-dashboard && systemctl is-active video-dashboard'
