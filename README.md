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

To move it to a Pi later: the code is stdlib-only and reads ARP from `/proc/net/arp` there. Set `iface_ip`/`iface` in
`config.json` to the Pi's VLAN 10 interface and run it under systemd like the AES67 dashboard.

## Config (`config.json`)

`iface_ip`/`iface`/`subnet`: the VLAN 10 interface. `devices`: devices mDNS doesn't find (Magewell). `labels`: friendly names by
mDNS hostname or IP. `consistent_groups`: encoders whose settings should match (differences raise an info alert).
`audio_dashboard`: where to fetch switch data from.
