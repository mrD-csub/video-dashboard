"""Read-only pollers for the video devices on the NDI VLAN.

BirdDog (Wallplate In, PLAY Pro): the unauthenticated REST API on :8080.
Magewell Pro Convert: /mwapi, which needs a login (secrets.json, written by add_secret.py).
Nothing in here changes device configuration.
"""

import hashlib
import http.cookiejar
import json
import os
import re
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.request
from collections import deque

HERE = os.path.dirname(os.path.abspath(__file__))
SECRETS = os.path.join(HERE, "secrets.json")


def load_secrets():
    try:
        with open(SECRETS) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def get_json(url, timeout=4, opener=None):
    with (opener or urllib.request.build_opener()).open(url, timeout=timeout) as f:
        body = f.read().decode("utf-8", "replace")
    try:
        return json.loads(body)
    except ValueError:
        return None  # BirdDog answers unknown paths with an HTML "Cannot GET" or "File Not Found!"


def arp_table(iface=None):
    """{ip: mac} from the OS neighbour cache (/proc/net/arp on Linux, `arp -an` on macOS)."""
    out = {}
    try:
        with open("/proc/net/arp") as f:
            for line in f.readlines()[1:]:
                p = line.split()
                if len(p) >= 6 and p[3] != "00:00:00:00:00:00" and (not iface or p[5] == iface):
                    out[p[0]] = p[3].lower()
        return out
    except OSError:
        pass
    try:
        text = subprocess.run(["arp", "-an"] + (["-i", iface] if iface else []), capture_output=True,
                              text=True, timeout=5).stdout
    except (OSError, subprocess.TimeoutExpired):
        return out
    for m in re.finditer(r"\((\d+\.\d+\.\d+\.\d+)\) at ([0-9a-f:]+) ", text):
        out[m.group(1)] = ":".join(x.zfill(2) for x in m.group(2).split(":"))  # macOS drops leading zeros
    return out


class Poller(threading.Thread):
    EVERY = 5
    SLOW_EVERY = 30

    def __init__(self, dev, store, lock):
        super().__init__(daemon=True)
        self.dev = dev
        self.name = dev["name"]
        self.store, self.lock = store, lock
        self.state = {"name": self.name, "host": dev["host"], "kind": self.KIND, "online": False,
                      "error": "not polled yet", "source": dev.get("source", "config")}
        self.fails = 0
        self.last_slow = 0
        self.stop = False

    def publish(self):
        with self.lock:
            self.store[self.name] = dict(self.state)

    def run(self):
        while not self.stop:
            now = time.time()
            try:
                self.poll(now)
                self.fails = 0
                self.state.update(online=True, error=None, last_ok=now)
            except Exception as e:  # keep polling whatever happens
                self.fails += 1
                err = str(getattr(e, "reason", e)) or e.__class__.__name__
                if self.fails >= 2:  # one slow answer isn't an outage
                    self.state.update(online=False, error=err)
                else:
                    self.state["last_error"] = err
            self.publish()
            time.sleep(self.EVERY)


class BirdDog(Poller):
    KIND = "birddog"
    bad_reads = 0  # decode reads in a row that came back empty

    def base(self):
        return f"http://{self.dev['host']}:{self.dev.get('port', 8080)}"

    def poll(self, now):
        b, s = self.base(), self.state
        s["mode"] = (get_json_text(b + "/operationmode") or "").strip()
        s["list"] = get_json(b + "/List") or {}
        enc = s["mode"].lower() == "encode"
        if enc:
            s["encode"] = get_json(b + "/encodesetup") or {}
            s.pop("decode", None)
            s.pop("decode_status", None)
            s.pop("connected_to", None)
        else:
            s["decode"] = get_json(b + "/decodesetup") or {}
            # it also answers {"error": "File operation failed"} or an empty body now and then while decoding
            # fine, so keep the last good reading until three reads in a row come back empty
            st = get_json(b + "/decodestatus") or {}
            if st.get("vid_res") or self.bad_reads >= 2 or "decode_status" not in s:
                s["decode_status"] = st
            try:
                src = (get_json(b + "/connectTo") or {}).get("sourceName")
                s.pop("connect_error", None)
                if src or self.bad_reads >= 2 or "connected_to" not in s:
                    s["connected_to"] = src
            except urllib.error.HTTPError as e:  # PLAY Pro's /connectTo can 500 while decode itself is fine
                s["connect_error"] = f"/connectTo answered {e.code}"
                src = s.get("connected_to")
            self.bad_reads = 0 if st.get("vid_res") and src else self.bad_reads + 1
            s.pop("encode", None)
        if now - self.last_slow >= self.SLOW_EVERY or "about" not in s:
            s["about"] = get_json(b + "/about") or {}
            s["transport"] = {k.lower(): v for k, v in (get_json(b + "/encodeTransport") or {}).items()}
            s["dis_server"] = get_json(b + "/NDIDisServer") or {}
            s["audio"] = get_json(b + "/analogaudiosetup") or {}
            self.last_slow = now

    def set_source(self, name):
        """Point a decoder at an NDI source by name."""
        req = urllib.request.Request(self.base() + "/connectTo", data=json.dumps({"sourceName": name}).encode(),
                                     headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=4) as f:
            f.read()
        self.state["connected_to"] = name
        self.publish()


def get_json_text(url, timeout=4):
    with urllib.request.urlopen(url, timeout=timeout) as f:
        return f.read().decode("utf-8", "replace")


class Magewell(Poller):
    """Magewell Pro Convert /mwapi. login takes the MD5 of the password and sets a sid cookie."""
    KIND = "magewell"
    EVERY = 5

    def __init__(self, dev, store, lock):
        super().__init__(dev, store, lock)
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.jar))
        self.logged_in = False
        self.refused_at = None  # secrets.json mtime when the device last refused our login
        self.drops = deque()  # (t, dropped frames) for the last 5 min
        self.api = threading.Lock()  # the poll thread and set_source share one session

    def call(self, method, **params):
        q = "&".join(f"{k}={urllib.request.quote(str(v))}" for k, v in params.items())
        url = f"http://{self.dev['host']}/mwapi?method={method}" + ("&" + q if q else "")
        return get_json(url, opener=self.opener) or {}

    def login(self):
        mtime = os.path.getmtime(SECRETS) if os.path.exists(SECRETS) else 0
        if self.refused_at == mtime:  # don't hammer the device (and risk a lockout) with a login it already refused
            raise RuntimeError(self.refused_msg)
        cred = next((m for m in load_secrets().get("magewell", []) if m.get("host") == self.dev["host"]), None)
        if not cred:
            self.state["needs_login"] = True
            raise RuntimeError("no login saved: run add_secret.py magewell " + self.dev["host"] + " <user>")
        j = self.call("login", id=cred["username"], **{"pass": hashlib.md5(cred["password"].encode()).hexdigest()})
        if j.get("status") != 0:
            self.state["needs_login"] = True
            self.refused_at = mtime
            self.refused_msg = (f"login refused (status {j.get('status')}): check the password in the web UI, "
                               f"then run add_secret.py magewell {self.dev['host']} <user> again")
            raise RuntimeError(self.refused_msg)
        self.state.pop("needs_login", None)
        self.logged_in = True

    def set_source(self, name):
        """Tune the decoder to an NDI source by name."""
        with self.api:
            for attempt in (1, 2):
                if not self.logged_in:
                    self.login()
                j = self.call("set-channel", **{"ndi-name": "true", "name": name})  # without ndi-name=true: status 7
                if j.get("status") == 0:
                    break
                self.logged_in = False
                if attempt == 2:
                    raise RuntimeError(f"set-channel status {j.get('status')}")
            self.state.setdefault("summary", {}).setdefault("ndi", {})["name"] = name
            self.state["connected_to"] = name
        self.publish()

    def poll(self, now):
        with self.api:
            self._poll(now)

    def _poll(self, now):
        for attempt in (1, 2):
            if not self.logged_in:
                self.login()
            j = self.call("get-summary-info")
            if j.get("status") == 0:
                break
            self.logged_in = False  # 37 = not logged in / session expired
            if attempt == 2:
                raise RuntimeError(f"get-summary-info status {j.get('status')}")
        self.state["summary"] = j.get("data", j)
        ndi = self.state["summary"].get("ndi") or {}
        drops = (ndi.get("video-drop-frames") or 0) + (ndi.get("audio-drop-frames") or 0)
        self.drops.append((now, drops))
        while len(self.drops) > 2 and now - self.drops[1][0] >= 300:
            self.drops.popleft()
        base = self.drops[0][1]
        self.state["drops_recent"] = drops - base if drops >= base else drops  # counter resets on a source change
        if now - self.last_slow >= self.SLOW_EVERY or "extra" not in self.state:
            extra = {}
            for m in ("get-ndi-config", "get-video-config", "get-ndi-sources", "get-signal-info"):
                r = self.call(m)
                if r.get("status") == 0:
                    extra[m] = r.get("data", r)
            self.state["extra"] = extra
            self.last_slow = now


KINDS = {"birddog": BirdDog, "magewell": Magewell}


def reachable(host, port, timeout=1.0):
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False
