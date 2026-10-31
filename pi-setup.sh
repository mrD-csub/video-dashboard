#!/bin/sh
# One-time setup on the MC Pi for the VLAN 10 USB Ethernet adapter and the video dashboard.
#
#   sudo sh ~/video-dashboard/pi-setup.sh <new-adapter-iface>      e.g. eth3 (see `ip -br link` after plugging it in)
#   DRY_RUN=1 sh ~/video-dashboard/pi-setup.sh <iface>              print what it would do, change nothing
#
# Why the renames: interface naming policies are masked on this Pi, so USB NICs are called ethN in detection order.
# With two USB NICs, the switch-OOB adapter (eth2 today) and the video adapter could swap names on a reboot, and
# the aes67switch-oob profile plus the AES67 dashboard's switch address (fe80::…%eth2) are bound to that name.
# Both USB NICs get fixed names by MAC: oobsw (AES67Switch OOB) and vid10 (VLAN 10). eth2 is renamed live
# (brought down for a second or two: switch-OOB monitoring only, no PTP or audio on it); eth1 is never touched.
set -eu

NEW=${1:-}
OOB_MAC=3c:18:a0:99:59:ac          # RTL8153 cabled to AES67Switch's OOB port
OOB_NAME=oobsw
VID_NAME=vid10
VID_ADDR=192.168.1.190/24
TONIC=/home/tonic
DRY=${DRY_RUN:-}

run() { echo "+ $*"; [ -n "$DRY" ] || "$@"; }
die() { echo "pi-setup: $*" >&2; exit 1; }
mac_of() { cat "/sys/class/net/$1/address" 2>/dev/null; }

[ -n "$NEW" ] || die "usage: sudo sh $0 <new-adapter-iface>  (e.g. eth3; see ip -br link)"
[ -n "$DRY" ] || [ "$(id -u)" = 0 ] || die "run with sudo (or DRY_RUN=1 to preview)"
case "$NEW" in eth0|eth1|lo|wlan*|tailscale*|"$OOB_NAME") die "$NEW is already in use, not the new adapter" ;; esac
if [ "$NEW" != "$VID_NAME" ]; then
  [ -e "/sys/class/net/$NEW" ] || die "no interface $NEW"
  VID_MAC=$(mac_of "$NEW")
  [ "$VID_MAC" != "$OOB_MAC" ] || die "$NEW is the switch-OOB adapter ($OOB_MAC), not the new one"
  readlink -f "/sys/class/net/$NEW/device" | grep -q usb || die "$NEW isn't a USB adapter"
else
  VID_MAC=$(mac_of "$VID_NAME")
fi
echo "video adapter: $NEW ($VID_MAC) -> $VID_NAME, $VID_ADDR, no gateway"

# 1. Fixed names by MAC from now on (NamePolicy= empty so Name= wins over the masked policies)
link() {  # file mac name
  if [ -n "$DRY" ]; then echo "+ write /etc/systemd/network/$1: $2 -> $3"; return; fi
  printf '[Match]\nMACAddress=%s\n\n[Link]\nNamePolicy=\nName=%s\n' "$2" "$3" > "/etc/systemd/network/$1"
}
link 10-usb-aes67switch-oob.link "$OOB_MAC" "$OOB_NAME"
link 11-usb-video-vlan10.link "$VID_MAC" "$VID_NAME"

# 2. Rename the switch-OOB adapter now and repoint everything that named eth2
OOB_NOW=$(for i in /sys/class/net/*; do [ "$(cat "$i/address" 2>/dev/null)" = "$OOB_MAC" ] && basename "$i"; done)
[ -n "$OOB_NOW" ] || die "switch-OOB adapter $OOB_MAC not found"
run nmcli con modify aes67switch-oob connection.interface-name "$OOB_NAME"
if [ "$OOB_NOW" != "$OOB_NAME" ]; then
  run nmcli con down aes67switch-oob || true
  run ip link set dev "$OOB_NOW" down
  run ip link set dev "$OOB_NOW" name "$OOB_NAME"
fi
run nmcli con up aes67switch-oob
for f in "$TONIC/aes67-dashboard/secrets.json" "$TONIC/aes67-dashboard/switch_known_hosts"; do
  [ -f "$f" ] && run sed -i "s/%$OOB_NOW\\b/%$OOB_NAME/g; s/%eth2\\b/%$OOB_NAME/g" "$f"
done

# 3. The video adapter: rename, then a static profile with no default route (DAD refuses a taken address)
if [ "$NEW" != "$VID_NAME" ]; then
  run ip link set dev "$NEW" down
  run ip link set dev "$NEW" name "$VID_NAME"
fi
if ! nmcli -t -f NAME con show | grep -qx video-vlan10; then
  run nmcli con add type ethernet con-name video-vlan10 ifname "$VID_NAME" \
    ipv4.method manual ipv4.addresses "$VID_ADDR" ipv4.never-default yes ipv4.ignore-auto-dns yes \
    ipv4.dad-timeout 3000 ipv6.method disabled connection.autoconnect yes
fi
run nmcli con up video-vlan10
[ "$(cat /proc/sys/net/ipv4/ip_forward)" = 0 ] || echo "WARNING: IP forwarding is on; this Pi would route between the audio and video VLANs"

# 4. The service, and a sudoers rule so deploy.sh can restart it without a password
run cp "$TONIC/video-dashboard/video-dashboard.service" /etc/systemd/system/
if [ -n "$DRY" ]; then echo "+ write /etc/sudoers.d/video-dashboard (visudo-checked)"; else
  printf 'tonic ALL=(root) NOPASSWD: /usr/bin/systemctl restart video-dashboard\n' > /tmp/video-dashboard.sudoers
  visudo -cf /tmp/video-dashboard.sudoers && install -m 440 /tmp/video-dashboard.sudoers /etc/sudoers.d/video-dashboard
  rm -f /tmp/video-dashboard.sudoers
fi
run systemctl daemon-reload
run systemctl enable --now video-dashboard
run systemctl restart aes67-dashboard   # picks up the %oobsw switch address

# 5. Check
[ -n "$DRY" ] && exit 0
sleep 5
ip -br addr show "$OOB_NAME"; ip -br addr show "$VID_NAME"
ping -c1 -W2 192.168.1.1 >/dev/null && echo "VLAN 10 gateway answers" || echo "WARNING: 192.168.1.1 doesn't answer on $VID_NAME (switch port in VLAN 10?)"
ping -c1 -W2 -I "$OOB_NAME" fe80::2a94:1ff:fe90:57cd >/dev/null && echo "AES67Switch OOB answers on $OOB_NAME" || echo "WARNING: AES67Switch OOB doesn't answer"
systemctl is-active video-dashboard aes67-dashboard
echo "done: http://192.168.1.190:8091 and http://192.168.2.190:8091"
