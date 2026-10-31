# Video / NDI dashboard (VLAN 10)

The video half of the show-control dashboard: http://192.168.1.104:8091 (also on the Mac's other addresses).
It is a sibling of the AES67 dashboard (http://192.168.2.190:8090); its header links across to it.

## What it watches

- **NDI sources**: mDNS (`_ndi._tcp`) on the VLAN 10 interface, merged with each BirdDog's own source list.
  A source counts as live only if it's advertised or its NDI port answers, because device lists go stale.
  Appear/disappear events are logged.
- **BirdDog** (Wallplate In, PLAY Pro): found by mDNS (`_birddog._tcp`) and polled on :8080 every 5 s.
  For encoders: mode, stream name, format, bandwidth, transport, whether it's actually sending.
  For decoders: selected source, received resolution and frame rate, output.
- **Magewell Pro Convert**: listed in `config.json` and polled through `/mwapi`. It needs a login:
  `python3 ~/video-dashboard/add_secret.py magewell 192.168.1.163 Admin` (prompts for the password, then saves it to
  `secrets.json` with mode 600).
- **Switches**: VLAN 10 ports, the MAC table (which port each host is on), IGMP snooping and querier, and multicast groups.
  This comes from the AES67 dashboard's read-only `/api/vlan?id=10`, so this site has no switch logins of its own.
  M4250 REST tokens are fixed per user, so two pollers sharing a login would log each other out.

Read-only throughout: nothing here changes device or switch settings.

## Running it

It runs on this Mac (DT-100C-Booth), which has VLAN 10 on `vlan1` (192.168.1.104). The MC Pi has no route to VLAN 10.

- Install, or reinstall after a code change: `./install.sh` (a launchd agent, `com.doretech.video-dashboard`).
- Restart: `launchctl kickstart -k gui/$(id -u)/com.doretech.video-dashboard`
- Log: `~/Library/Logs/video-dashboard.log`

launchd starts `VideoDashboard.app`, a small AppleScript applet that runs `server.py`. That gives the server its own app
identity (`com.doretech.video-dashboard`, with an `NSLocalNetworkUsageDescription`), so macOS Local Network privacy lets it
reach the VLAN. Run directly as `python3` under launchd, every connection failed with "No route to host".
`install.sh` builds the applet when it is missing (it is not in git) and leaves an existing one alone.

## Moving it to the MC Pi

The plan: a USB Ethernet adapter on the MC Pi, cabled to a VLAN 10 access port, serving both dashboards. Gigabit
(RTL8153, the same chip as the switch-OOB adapter) is preferred over 10/100 for headroom if NDI ever goes multicast.
The dashboard itself needs well under 1 Mb/s.

1. **From this Mac:** `./deploy.sh`. It copies the code to `~/video-dashboard` on the Pi, and on the first run makes
   `config.json` from `config.pi.json` (`iface_ip` 192.168.1.190, switch data from `http://127.0.0.1:8090`).
   Until the service is installed, it only copies files.
2. **On the Pi:** save the Magewell login: `python3 ~/video-dashboard/add_secret.py magewell 192.168.1.163 Admin`.
3. **Plug in the adapter and cable it to a VLAN 10 access port.** AES67Switch carries VLAN 10 only on its uplink, so
   either set a free AES67Switch port to VLAN 10 access, or use a booth M4250 VLAN 10 port (8, 10 and 12 are in VLAN 10).
   Find its name with `ip -br link` (probably `eth3`).
4. **On the Pi:** preview with `DRY_RUN=1 sh ~/video-dashboard/pi-setup.sh eth3`, then run it with
   `sudo sh ~/video-dashboard/pi-setup.sh eth3`. It does the following:
   - Gives both USB NICs fixed names by MAC: the switch-OOB adapter `eth2` becomes `oobsw` and the new one becomes `vid10`.
     Naming policies are masked on this Pi, so two USB NICs could otherwise swap `ethN` names on a reboot.
     `eth2` is renamed live: switch-OOB monitoring drops for a second or two, and PTP and audio on `eth1` aren't touched.
   - Repoints the `aes67switch-oob` profile and the AES67 dashboard's `secrets.json` and `switch_known_hosts`
     (`%eth2` → `%oobsw`), then restarts the AES67 dashboard.
   - Adds NetworkManager profile `video-vlan10`: 192.168.1.190/24, **no default route** (`ipv4.never-default`), and
     duplicate-address detection. It warns if IP forwarding is on, which would make the Pi route between the VLANs.
   - Installs `video-dashboard.service` (User=tonic, Nice=10, so it stays behind ptp4l and phc2sys) and a sudoers rule
     for restarting it. After that, `./deploy.sh` restarts it without a password.
5. **On this Mac,** once the Pi version looks right, stop the Mac copy:
   `launchctl bootout gui/$(id -u)/com.doretech.video-dashboard`.

Both dashboards listen on all interfaces, so after the move both are reachable at the Pi's audio and video addresses
(192.168.2.190 and 192.168.1.190, ports 8090 and 8091).

## Config (`config.json`)

`iface_ip`/`iface`/`subnet`: the VLAN 10 interface. `devices`: devices mDNS doesn't find (Magewell). `labels`: friendly names by
mDNS hostname or IP. `consistent_groups`: encoders whose settings should match (differences raise an info alert).
`audio_dashboard`: where to fetch switch data from.
