"""Stream stability history: state runs per receiver and per NDI source, plus per-minute receiver metrics.

Sampled from each snapshot every SAMPLE_EVERY seconds. A state run is [start, end, state, label] and is extended
while state and label stay the same; a gap longer than GAP_AFTER (dashboard not running) starts a new run, so
the gap shows up as missing time rather than as an outage. Kept for KEEP seconds in history.json.
"""

import json
import os
import re
import threading
import time

SAMPLE_EVERY = 10
GAP_AFTER = 45
KEEP = 7 * 86400

lock = threading.Lock()
series = {}    # id -> {"kind": "receiver"|"source", "name", "runs": [[start, end, state, label], ...]}
metrics = {}   # receiver name -> [[minute, kbps_sum, n, drops, fps_min, jitter_max], ...]
last_drops = {}  # receiver name -> last cumulative drop counter (Magewell)


def load(path):
    try:
        with open(path) as f:
            st = json.load(f)
        series.update(st.get("series", {}))
        metrics.update(st.get("metrics", {}))
    except (OSError, ValueError):
        pass


def save(path):
    with lock:
        body = json.dumps({"series": series, "metrics": metrics}, separators=(",", ":"))
    with open(path + ".tmp", "w") as f:
        f.write(body)
    os.replace(path + ".tmp", path)


def _mbps(s):
    m = re.match(r"\s*([\d.]+)\s*([KMG]?)bps", str(s or ""), re.I)
    if not m:
        return None
    return float(m.group(1)) * {"": 1e-6, "K": 1e-3, "M": 1, "G": 1000}[m.group(2).upper()]


def receiver_sample(dev, live_names):
    """(state, label, mbps, drops_delta, fps, jitter) for a decoder in the snapshot."""
    name = dev["name"]
    if not dev.get("online"):
        return "down", "device not answering", None, 0, None, None
    if dev["kind"] == "magewell":
        n = (dev.get("summary") or {}).get("ndi") or {}
        src = n.get("name") or "nothing selected"
        drops = (n.get("video-drop-frames") or 0) + (n.get("audio-drop-frames") or 0)
        prev = last_drops.get(name)
        last_drops[name] = drops
        delta = drops - prev if prev is not None and drops >= prev and n.get("name") else 0
        if dev.get("no_video"):
            return ("warn", f"{src}: " + ("source offline" if src not in live_names else "no video"),
                    None, delta, None, None)
        fmt = f"{n.get('video-width')}x{n.get('video-height')} {n.get('video-field-rate') or 0:g}"
        return ("ok", f"{src} · {fmt}", (n.get("video-bit-rate") or 0) / 1000, delta,
                n.get("video-field-rate"), n.get("video-jitter"))
    st = dev.get("decode_status") or {}
    src = dev.get("connected_to") or "nothing selected"
    if dev.get("no_video"):
        return "warn", f"{src}: " + ("source offline" if src not in live_names else "no video"), None, 0, None, None
    try:
        fps = float(st.get("vid_fr") or 0)
    except ValueError:
        fps = None
    return "ok", f"{src} · {st.get('vid_res')} {fps or 0:g}", _mbps(st.get("avbr")), 0, fps, None


def _extend(sid, kind, name, state, label, now):
    s = series.setdefault(sid, {"kind": kind, "name": name, "runs": []})
    runs = s["runs"]
    if runs and runs[-1][2] == state and runs[-1][3] == label and now - runs[-1][1] <= GAP_AFTER:
        runs[-1][1] = now
    else:
        start = runs[-1][1] if runs and now - runs[-1][1] <= GAP_AFTER else now
        runs.append([start, now, state, label])


def record(snap, now=None):
    now = now or time.time()
    live_names = {s["name"] for s in snap["sources"] if s.get("live")}
    with lock:
        for dev in snap["devices"]:
            if not (dev["kind"] == "magewell" or dev.get("decode") is not None):
                continue
            state, label, mbps, drops, fps, jitter = receiver_sample(dev, live_names)
            _extend("rx:" + dev["name"], "receiver", dev["name"], state, label, now)
            minute = int(now // 60 * 60)
            rows = metrics.setdefault(dev["name"], [])
            if not rows or rows[-1][0] != minute:
                rows.append([minute, 0.0, 0, 0, None, None])
            r = rows[-1]
            if mbps is not None:
                r[1] += mbps
                r[2] += 1
            r[3] += drops
            if fps is not None:
                r[4] = fps if r[4] is None else min(r[4], fps)
            if jitter is not None:
                r[5] = jitter if r[5] is None else max(r[5], jitter)
        for s in snap["sources"]:
            if s.get("router") or s.get("stale_only"):
                continue
            sid = "src:" + s["name"]
            if s.get("live") or sid in series:  # start tracking a source once it has been seen live
                _extend(sid, "source", s["name"], "ok" if s.get("live") else "down",
                        s.get("ip") or "" if s.get("live") else "not on the network", now)
        cut = now - KEEP
        for sid in list(series):
            runs = [r for r in series[sid]["runs"] if r[1] >= cut]
            if runs:
                series[sid]["runs"] = runs
            else:
                del series[sid]
        for name in list(metrics):
            metrics[name] = [r for r in metrics[name] if r[0] >= cut]


def _stats(runs, start, end):
    covered = up = 0.0
    interruptions, longest, prev = 0, 0.0, None
    for s, e, state, _ in runs:
        s, e = max(s, start), min(e, end)
        if e < s:
            continue
        covered += e - s
        if state == "ok":
            up += e - s
        else:
            longest = max(longest, e - s)
            if prev == "ok":
                interruptions += 1
        prev = state
    return {"uptime": up / covered if covered else None, "covered": covered,
            "interruptions": interruptions, "longest_outage": longest}


def query(hours):
    now = time.time()
    start = now - hours * 3600
    out = []
    with lock:
        for sid, s in series.items():
            runs = [r for r in s["runs"] if r[1] >= start]
            if not runs:
                continue
            item = {"id": sid, "kind": s["kind"], "name": s["name"], "runs": runs,
                    "current": runs[-1] if now - runs[-1][1] <= GAP_AFTER else None, **_stats(runs, start, now)}
            if s["kind"] == "receiver":
                rows = [r for r in metrics.get(s["name"], []) if r[0] >= start]
                step = max(1, -(-len(rows) // 240))  # at most ~240 points per sparkline
                pts = []
                for i in range(0, len(rows), step):
                    chunk = rows[i:i + step]
                    n = sum(r[2] for r in chunk)
                    fpss = [r[4] for r in chunk if r[4] is not None]
                    jit = [r[5] for r in chunk if r[5] is not None]
                    pts.append([chunk[0][0], round(sum(r[1] for r in chunk) / n, 2) if n else None,
                                sum(r[3] for r in chunk), min(fpss) if fpss else None, max(jit) if jit else None])
                item["metrics"] = pts
                item["drops"] = sum(r[3] for r in rows)
            out.append(item)
    out.sort(key=lambda x: (x["kind"] != "receiver", x["name"].lower()))
    return {"now": now, "start": start, "hours": hours, "sample_every": SAMPLE_EVERY, "series": out}
