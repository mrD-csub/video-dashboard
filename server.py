#!/usr/bin/env python3
"""Video / NDI dashboard for VLAN 10.

Finds NDI sources and BirdDog devices over mDNS on the video VLAN, polls BirdDog and Magewell
devices, and takes the switch view of the VLAN (ports, MAC table, IGMP) from the AES67 dashboard's
/api/vlan endpoint, so this site needs no switch logins of its own. Stdlib only.
"""

import ipaddress
import json
import os
import socket
import sys
import threading
import time
import urllib.parse
import urllib.request
from collections import deque
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

import devices
import history
import mdns

HERE = os.path.dirname(os.path.abspath(__file__))
STATIC = os.path.join(HERE, "static")
STATE = os.path.join(HERE, "state.json")
HISTORY = os.path.join(HERE, "history.json")

DEFAULTS = {
    "listen": "0.0.0.0", "port": 8091, "vlan": 10, "vlan_name": "Video / NDI",
    "iface_ip": "192.168.1.104", "iface": None, "subnet": "192.168.1.0/24",
    "audio_dashboard": "http://192.168.2.190:8090",
    "devices": [], "labels": {}, "consistent_groups": [],
    "browse_every": 10, "gone_after": 30,
}
SERVICES = ["_ndi._tcp", "_birddog._tcp", "_http._tcp"]
CONSISTENT_KEYS = ["VideoSampleRate", "VideoCSC", "BandwidthMode", "BandwidthSelect", "NDIAudio", "ScreenSaverMode", "TallyMode"]

lock = threading.Lock()
device_state = {}   # poller name -> state
pollers = {}        # poller name -> Poller
disc = {"probe": {}, "mdns": {}, "mdns_ok": None, "mdns_error": None, "arp": {}, "vlan": None, "vlan_error": None, "vlan_ok": None}
sources_seen = {}   # NDI name -> {"first", "last"}
events = deque(maxlen=500)
active_alerts = {}  # key -> alert
snapshot = None


def load_config():
    cfg = dict(DEFAULTS)
    try:
        with open(os.path.join(HERE, "config.json")) as f:
            cfg.update(json.load(f))
    except FileNotFoundError:
        pass
    cfg["_net"] = ipaddress.ip_network(cfg["subnet"], strict=False)
    return cfg


def in_subnet(cfg, ip):
    try:
        return ipaddress.ip_address(ip) in cfg["_net"]
    except ValueError:
        return False


def load_state():
    try:
        with open(STATE) as f:
            st = json.load(f)
        events.extend(st.get("events", []))
        sources_seen.update(st.get("sources_seen", {}))
    except (OSError, ValueError):
        pass


def save_state():
    tmp = STATE + ".tmp"
    with lock:
        body = json.dumps({"events": list(events), "sources_seen": sources_seen})
    with open(tmp, "w") as f:
        f.write(body)
    os.replace(tmp, STATE)


def log_event(level, scope, msg, kind="alert"):
    events.appendleft({"t": time.time(), "level": level, "scope": scope, "msg": msg, "kind": kind})


def add_poller(dev):
    cls = devices.KINDS[dev["kind"]]
    p = cls(dev, device_state, lock)
    pollers[dev["name"]] = p
    p.start()


class Discovery(threading.Thread):
    """mDNS browse, ARP poke/read and the switch view, every browse_every seconds."""

    def __init__(self, cfg):
        super().__init__(daemon=True)
        self.cfg = cfg
        self.last_poke = 0

    def poke_subnet(self):
        """A UDP datagram to every address makes the OS ARP for it, so the neighbour table lists every
        live host on the VLAN without spawning pings. Port 9 (discard); nothing listens there."""
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.bind((self.cfg["iface_ip"], 0))
            for ip in list(self.cfg["_net"].hosts())[:1022]:
                try:
                    s.sendto(b"", (str(ip), 9))
                except OSError:
                    pass
        finally:
            s.close()

    def probe_listed(self):
        """TCP-connect to every NDI address a device's source list names: those lists go stale, so a
        listed source only counts as live if its port answers (or it's advertised over mDNS)."""
        with lock:
            addrs = {a for v in device_state.values() for n, a in (v.get("list") or {}).items() if n != "None"}
        res = {}

        def check(a):
            host, _, port = a.rpartition(":")
            res[a] = in_subnet(self.cfg, host) and devices.reachable(host, int(port or 0), 1.0)
        ts = [threading.Thread(target=check, args=(a,)) for a in addrs]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        with lock:
            disc["probe"] = res

    def run(self):
        cfg = self.cfg
        while True:
            now = time.time()
            try:
                found = mdns.browse(SERVICES, cfg["iface_ip"])
                with lock:
                    disc.update(mdns=found, mdns_ok=now, mdns_error=None)
                for bd in found.get("_birddog._tcp", []):
                    name = cfg["labels"].get(bd["instance"], bd["instance"])
                    if not bd.get("ip"):
                        continue
                    p = pollers.get(name) or next((q for q in pollers.values() if q.dev["host"] == bd["ip"]), None)
                    if p is None:
                        add_poller({"name": name, "host": bd["ip"], "port": bd.get("port") or 8080,
                                    "kind": "birddog", "source": "mDNS", "hostname": bd["instance"]})
                    elif p.dev["host"] != bd["ip"] and p.KIND == "birddog":
                        log_event("info", name, f"address changed {p.dev['host']} → {bd['ip']} (DHCP)", kind="change")
                        p.dev["host"] = bd["ip"]
                        p.state["host"] = bd["ip"]
            except Exception as e:
                with lock:
                    disc["mdns_error"] = str(e)
            try:
                if now - self.last_poke > 120:
                    self.poke_subnet()
                    self.last_poke = now
                    time.sleep(1)
                arp = {ip: mac for ip, mac in devices.arp_table(cfg.get("iface")).items() if in_subnet(cfg, ip)}
                with lock:
                    disc["arp"] = arp
            except Exception:
                pass
            self.probe_listed()
            if cfg.get("audio_dashboard"):
                try:
                    url = cfg["audio_dashboard"].rstrip("/") + f"/api/vlan?id={cfg['vlan']}"
                    with urllib.request.urlopen(url, timeout=6) as f:
                        v = json.load(f)
                    with lock:
                        disc.update(vlan=v, vlan_ok=now, vlan_error=None)
                except Exception as e:
                    with lock:
                        disc["vlan_error"] = str(getattr(e, "reason", e))
            time.sleep(max(1, cfg["browse_every"] - (time.time() - now)))


def split_ndi(name):
    """'MACHINE (stream)' -> ('MACHINE', 'stream')."""
    if name.endswith(")") and " (" in name:
        i = name.rindex(" (")
        return name[:i], name[i + 2:-1]
    return name, ""


def build_snapshot(cfg):
    now = time.time()
    with lock:
        devs = {k: dict(v) for k, v in device_state.items()}
        d = {k: (dict(v) if isinstance(v, dict) else v) for k, v in disc.items()}
    alerts = []

    def alert(level, scope, msg, key):
        alerts.append({"level": level, "scope": scope, "msg": msg, "key": key})

    # ---- NDI sources: mDNS adverts plus what each BirdDog's finder lists ----
    srcs = {}
    for s in d["mdns"].get("_ndi._tcp", []):
        e = srcs.setdefault(s["instance"], {"name": s["instance"], "mdns": None, "listed_by": []})
        e["mdns"] = {"ip": s["ip"], "port": s["port"], "host": s["host"],
                     "groups": s["txt"].get("groups", ""), "routing": "routing" in s["txt"]}
    for dev in devs.values():
        for name, addr in (dev.get("list") or {}).items():
            if name == "None":
                continue
            e = srcs.setdefault(name, {"name": name, "mdns": None, "listed_by": []})
            ip = addr.rsplit(":", 1)[0]
            e["listed_by"].append({"device": dev["name"], "addr": addr, "in_vlan": in_subnet(cfg, ip),
                                   "answers": d["probe"].get(addr)})
    for name, e in srcs.items():
        e["machine"], e["stream"] = split_ndi(name)
        addrs = [e["mdns"]["ip"]] if e["mdns"] and e["mdns"]["ip"] else []
        addrs += [x["addr"].rsplit(":", 1)[0] for x in e["listed_by"]]
        e["ip"] = next((a for a in addrs if in_subnet(cfg, a)), addrs[0] if addrs else None)
        e["live"] = bool(e["mdns"]) or any(x["answers"] for x in e["listed_by"])
        e["stale_only"] = not e["mdns"] and e["listed_by"] and not any(x["in_vlan"] for x in e["listed_by"])
        e["router"] = bool(e["mdns"] and e["mdns"]["routing"]) or "NDIRECV_ROUTER" in name
        groups = (e["mdns"] or {}).get("groups", "")
        e["private_group"] = bool(groups) and "public" not in [g.strip().lower() for g in groups.split(",")]

    # appear / disappear events (an mDNS answer can be missed, so "gone" waits gone_after seconds)
    with lock:
        for name, e in srcs.items():
            if not e["live"]:
                continue
            seen = sources_seen.get(name)
            if not seen or seen.get("gone"):
                log_event("info", "NDI", f"source appeared: {name}" + (f" ({e['ip']})" if e["ip"] else ""), kind="source")
                sources_seen[name] = {"first": now, "last": now}
            else:
                seen["last"] = now
        for name, seen in sources_seen.items():
            if not seen.get("gone") and now - seen["last"] > cfg["gone_after"] and d["mdns_ok"]:
                seen["gone"] = now
                log_event("warn", "NDI", f"source disappeared: {name}", kind="source")
    for name, seen in sources_seen.items():
        if name not in srcs and not seen.get("gone"):
            srcs[name] = {"name": name, "machine": split_ndi(name)[0], "stream": split_ndi(name)[1], "mdns": None,
                          "listed_by": [], "live": False, "missing_since": seen["last"]}
    for name, e in srcs.items():
        seen = sources_seen.get(name) or {}
        e["first_seen"], e["gone"] = seen.get("first"), seen.get("gone")
    live_names = {n for n, e in srcs.items() if e["live"]}

    # ---- devices ----
    encoders = []
    for dev in devs.values():
        name = dev["name"]
        if not dev.get("online"):
            if dev.get("needs_login"):
                alert("info", name, f"can't read status: {dev.get('error')}", f"dev-{name}-login")
            elif dev.get("error") != "not polled yet":
                alert("crit", name, f"not answering at {dev['host']}: {dev.get('error')}", f"dev-{name}-down")
            continue
        if dev["kind"] == "magewell":
            s = dev.get("summary") or {}
            ndi, info = s.get("ndi") or {}, s.get("device") or {}
            src = ndi.get("name") or None
            dev["connected_to"] = src
            dev["no_video"] = not ndi.get("connected") or not ndi.get("video-width")
            if src and src not in live_names:
                alert("warn", name, f"decoding \"{src}\", which isn't on the network", f"dev-{name}-nosrc")
            elif dev["no_video"]:
                alert("warn", name, f"no video from \"{src or 'nothing selected'}\"", f"dev-{name}-novideo")
            if info.get("output-state") and info["output-state"] != "connected":
                alert("warn", name, f"HDMI output is {info['output-state']}", f"dev-{name}-hdmi")
            if dev.get("drops_recent"):
                alert("warn", name, f"{dev['drops_recent']} dropped frames in the last 5 min", f"dev-{name}-drops")
            if (info.get("core-temp") or 0) > 80:
                alert("warn", name, f"running hot: {info['core-temp']:.0f} °C", f"dev-{name}-temp")
            if info.get("up-to-date") is False:
                alert("info", name, "firmware update available", f"dev-{name}-fw")
            continue
        if dev["kind"] != "birddog":
            continue
        about = dev.get("about") or {}
        host = about.get("HostName") or name
        if about.get("NetworkConfigMethod") == "dhcp":
            alert("info", name, f"uses DHCP ({dev['host']}); a static address is safer for show gear",
                  f"dev-{name}-dhcp")
        if about.get("Status") and about["Status"] != "active":
            alert("info", name, f"device status is \"{about['Status']}\"", f"dev-{name}-status")
        ds = dev.get("dis_server") or {}
        if ds.get("NDIDisServ", "").lower().endswith("en") and not in_subnet(cfg, ds.get("NDIDisServIP", "")):
            alert("warn", name, f"NDI discovery server {ds.get('NDIDisServIP')} is outside VLAN {cfg['vlan']}",
                  f"dev-{name}-dis")
        stale = [f"{n} → {a}" for n, a in (dev.get("list") or {}).items()
                 if n != "None" and not in_subnet(cfg, a.rsplit(":", 1)[0])]
        if stale:
            alert("warn", name, f"its NDI source list points outside VLAN {cfg['vlan']} ({'; '.join(stale)}); "
                  "a reboot usually clears an out-of-date list", f"dev-{name}-stale")
        if dev.get("encode") is not None:
            enc = dev["encode"]
            stream = enc.get("StreamName", "")
            expected = f"{host.upper()} ({stream})"
            own = [n for n in (dev.get("list") or {}) if split_ndi(n)[0].upper() == host.upper()]
            dev["ndi_name"] = expected
            # the device's own list goes stale, so it only overrides the configured name when that isn't live
            if expected not in live_names and own and expected not in own:
                dev["ndi_name"] = next((n for n in own if n in live_names), own[0])
                alert("warn", name, f"configured stream \"{stream}\" is published as \"{split_ndi(own[0])[1]}\"; "
                      "receivers saved to the old name won't find it", f"dev-{name}-rename")
            dev["sending"] = dev["ndi_name"] in live_names
            if not dev["sending"]:
                alert("warn", name, f"isn't sending NDI: \"{dev['ndi_name']}\" isn't advertised and nothing answers on its "
                      "NDI port (no HDMI input?)", f"dev-{name}-notsending")
            elif dev["ndi_name"] not in {s["instance"] for s in d["mdns"].get("_ndi._tcp", [])}:
                alert("info", name, f"\"{dev['ndi_name']}\" isn't advertised over mDNS on VLAN {cfg['vlan']}; "
                      "receivers that rely on mDNS won't list it", f"dev-{name}-nomdns")
            encoders.append(dev)
        if dev.get("decode") is not None:
            st = dev.get("decode_status") or {}
            src = dev.get("connected_to")
            dev["no_video"] = st.get("vid_res") in ("0x0", "", None) or st.get("vid_fr") in ("0.00", "0")
            if src and src not in live_names:
                alert("warn", name, f"decoding \"{src}\", which isn't on the network: HDMI output is "
                      f"{(dev['decode'].get('ScreenSaverMode') or 'screensaver').replace('SS', '').lower()}",
                      f"dev-{name}-nosrc")
            elif dev["no_video"]:
                alert("warn", name, f"no video from \"{src or 'nothing selected'}\"", f"dev-{name}-novideo")

    for group in cfg["consistent_groups"] or [[e["name"] for e in encoders]]:
        members = [e for e in encoders if e["name"] in group]
        for k in CONSISTENT_KEYS:
            vals = {e["name"]: e["encode"].get(k) for e in members if k in e["encode"]}
            if len(set(vals.values())) > 1:
                alert("info", "Encoders", f"{k} differs: " + ", ".join(f"{n} {v}" for n, v in vals.items()),
                      f"enc-{k}")

    # ---- hosts on the VLAN, located on the switches ----
    vlan = d.get("vlan") or {}
    sws = vlan.get("switches") or []
    sw_names = {s["name"] for s in sws} | {s.get("sysname") for s in sws if s.get("sysname")}
    names_by_ip = {}
    for t, items in d["mdns"].items():
        for s in items:
            if s.get("ip"):
                names_by_ip.setdefault(s["ip"], set()).add((s["host"] or "").removesuffix(".local") if t == "_ndi._tcp" else s["instance"])
    dev_by_ip = {v["host"]: v for v in devs.values()}
    hosts = []
    for ip in sorted(set(d["arp"]) | set(dev_by_ip) | set(names_by_ip), key=lambda x: tuple(int(p) for p in x.split(".")) if x.count(".") == 3 else (999,)):
        if not in_subnet(cfg, ip) or ip in (str(cfg["_net"].network_address), str(cfg["_net"].broadcast_address)):
            continue
        mac = d["arp"].get(ip)
        dv = dev_by_ip.get(ip)
        if not mac and dv and (dv.get("about") or {}).get("SerialNumber"):
            sn = dv["about"]["SerialNumber"]
            mac = ":".join(sn[i:i + 2] for i in range(0, 12, 2)) if len(sn) == 12 else None
        h = {"ip": ip, "mac": mac, "names": sorted(n for n in names_by_ip.get(ip, ()) if n),
             "label": cfg["labels"].get(ip) or (dv["name"] if dv else None), "device": dv["name"] if dv else None,
             "kind": dv["kind"] if dv else None, "ports": []}
        if ip == cfg["iface_ip"]:
            h["label"] = h["label"] or "this dashboard"
        for sw in sws:
            ports = {p["id"]: p for p in sw.get("ports", [])}
            for e in (sw.get("fdb") or {}).get(mac or "-", []):
                p = ports.get(e["port"], {})
                via = (p.get("lldp") or {}).get("name")
                if via and via in sw_names:
                    continue  # learned through an uplink to another monitored switch
                h["ports"].append({"switch": sw["name"], "port": e["port"], "desc": p.get("desc"), "up": p.get("up"),
                                   "speed": p.get("speed"), "rx_mbps": p.get("rx_mbps"), "tx_mbps": p.get("tx_mbps"),
                                   "crc_recent": p.get("crc_recent"), "errors_recent": p.get("errors_recent"),
                                   "drops_recent": p.get("drops_recent"), "poe": p.get("poe"), "via": via})
        hosts.append(h)
        who = h["label"] or (h["names"][0] if h["names"] else ip)
        if h["kind"] or any(n for n in h["names"]):
            for p in h["ports"]:
                where = f"{p['switch']} port {p['port']}"
                if p["speed"] == "100M" and h["kind"]:
                    alert("warn", who, f"linked at 100 Mb on {where}: too slow for full-bandwidth NDI", f"host-{ip}-100m")
                if (p.get("crc_recent") or 0) > 0:
                    alert("warn", who, f"{p['crc_recent']} CRC errors in the last 5 min on {where} (cable?)", f"host-{ip}-crc")

    if d.get("mdns_error"):
        alert("crit", "Dashboard", f"can't reach VLAN {cfg['vlan']} from {cfg['iface_ip']}: {d['mdns_error']} "
              "(is the VLAN interface up with that address?)", "self-novlan")

    # ---- the VLAN on the switches ----
    if cfg.get("audio_dashboard") and not d.get("vlan_ok"):
        alert("info", "Switches", f"no switch data: AES67 dashboard not reachable ({d.get('vlan_error')})", "sw-none")
    elif d.get("vlan_ok") and now - d["vlan_ok"] > 60:
        alert("info", "Switches", f"switch data is {int(now - d['vlan_ok'])} s old ({d.get('vlan_error')})", "sw-stale")
    queriers = []
    for sw in sws:
        if not sw.get("online"):
            alert("warn", sw["name"], f"switch not answering the AES67 dashboard: {sw.get('error')}", f"sw-{sw['name']}-down")
        q = (sw.get("igmp") or {}).get("querier") or {}
        if q.get("Operational State") == "Querier":
            queriers.append((sw["name"], q.get("Querier VLAN Address")))
        if sw.get("ports") and not sw.get("igmp_snooping"):
            alert("info", sw["name"], f"IGMP snooping is off on VLAN {cfg['vlan']}: multicast NDI would flood every port",
                  f"sw-{sw['name']}-nosnoop")
    if sws and any(s.get("igmp") for s in sws):
        if not queriers:
            alert("warn", "Switches", f"no IGMP querier on VLAN {cfg['vlan']}: multicast NDI groups will time out",
                  "sw-noquerier")
        for n, addr in queriers:
            if addr in ("0.0.0.0", None, ""):
                alert("info", n, f"is the VLAN {cfg['vlan']} IGMP querier with source address 0.0.0.0; some NDI "
                      "devices ignore such queries (only matters for multicast NDI)", f"sw-{n}-q0")

    # ---- raise / clear events ----
    keys = {a["key"]: a for a in alerts}
    with lock:
        for k, a in keys.items():
            if k not in active_alerts:
                a["since"] = now
                active_alerts[k] = a
                log_event(a["level"], a["scope"], a["msg"])
            else:
                a["since"] = active_alerts[k]["since"]
                active_alerts[k] = a
        for k in [k for k in active_alerts if k not in keys]:
            a = active_alerts.pop(k)
            log_event("ok", a["scope"], "cleared: " + a["msg"])
        ev = list(events)[:200]
    order = {"crit": 0, "warn": 1, "info": 2}
    alerts.sort(key=lambda a: (order[a["level"]], a["scope"]))
    for dev in devs.values():
        for k in ("list",):
            dev[k] = dev.get(k) or {}
    return {
        "generated": now, "vlan": cfg["vlan"], "vlan_name": cfg["vlan_name"], "subnet": cfg["subnet"],
        "iface_ip": cfg["iface_ip"], "audio_dashboard": cfg.get("audio_dashboard"),
        "sources": sorted(srcs.values(), key=lambda e: (not e["live"], e["name"].lower())),
        "devices": sorted(devs.values(), key=lambda v: (v["kind"], v["name"])),
        "hosts": hosts, "switches": sws, "switch_data_age": (now - d["vlan_ok"]) if d.get("vlan_ok") else None,
        "mdns_ok": d.get("mdns_ok"), "mdns_error": d.get("mdns_error"),
        "http_services": d["mdns"].get("_http._tcp", []),
        "alerts": alerts, "events": ev,
    }


class Evaluator(threading.Thread):
    def __init__(self, cfg):
        super().__init__(daemon=True)
        self.cfg = cfg

    def run(self):
        global snapshot
        last_save = last_sample = last_hist_save = 0
        started = time.time()
        while True:
            try:
                snap = build_snapshot(self.cfg)
                with lock:
                    snapshot = snap
                # wait for discovery to settle after a start, or every source would record a drop-out
                if time.time() - started > self.cfg["gone_after"] and time.time() - last_sample >= history.SAMPLE_EVERY:
                    history.record(snap)
                    last_sample = time.time()
                if time.time() - last_save > 30:
                    save_state()
                    last_save = time.time()
                if time.time() - last_hist_save > 60:
                    history.save(HISTORY)
                    last_hist_save = time.time()
            except Exception as e:
                print("evaluate failed:", repr(e), file=sys.stderr, flush=True)
            time.sleep(2)


def make_handler():
    class Handler(SimpleHTTPRequestHandler):
        def __init__(self, *a, **kw):
            super().__init__(*a, directory=STATIC, **kw)

        def log_message(self, fmt, *args):
            pass

        def end_headers(self):
            self.send_header("Cache-Control", "no-store" if self.path.startswith("/api/") else "no-cache")
            super().end_headers()

        def do_GET(self):
            if self.path.split("?")[0] == "/api/history":
                qs = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
                try:
                    hours = min(168.0, max(0.25, float(qs.get("hours", ["24"])[0])))
                except ValueError:
                    hours = 24.0
                body = json.dumps(history.query(hours)).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path.split("?")[0] == "/api/video":
                with lock:
                    snap = snapshot
                body = json.dumps(snap or {"generated": None, "starting": True}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            super().do_GET()

        def do_POST(self):
            if self.path.split("?")[0] != "/api/source":
                return self.send_error(404)
            try:
                # JSON-only, so a cross-site form can't post here without a CORS preflight we never answer
                if self.headers.get("Content-Type", "").split(";")[0] != "application/json":
                    raise ValueError("expected application/json")
                req = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
                p = pollers.get(req.get("device"))
                name = (req.get("name") or "").strip()
                if not p or not name or not (isinstance(p, devices.Magewell) or p.state.get("decode") is not None):
                    raise ValueError("need a decoder and a source name")
                old = p.state.get("connected_to") or (p.state.get("summary") or {}).get("ndi", {}).get("name")
                p.set_source(name)
                log_event("info", p.name, f"source changed {old or '—'} → {name} (from the dashboard)", kind="change")
                code, out = 200, {"ok": True}
            except Exception as e:
                code, out = 400, {"ok": False, "error": str(e)}
            body = json.dumps(out).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    return Handler


def main():
    cfg = load_config()
    load_state()
    history.load(HISTORY)
    for dev in cfg["devices"]:
        add_poller(dict(dev, source="config"))
    Discovery(cfg).start()
    Evaluator(cfg).start()
    import atexit
    import signal
    atexit.register(save_state)
    atexit.register(history.save, HISTORY)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    srv = ThreadingHTTPServer((cfg["listen"], cfg["port"]), make_handler())
    print(f"Video dashboard on http://{cfg['listen']}:{cfg['port']} (VLAN {cfg['vlan']}, {cfg['subnet']})", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        sys.exit(0)


if __name__ == "__main__":
    main()
