"""Minimal one-shot mDNS browser (stdlib only, so it runs the same on macOS and a Pi).

Queries are sent from an ephemeral port ("legacy unicast", RFC 6762 §6.7), so responders answer
straight back to us and nothing has to share UDP 5353 with mDNSResponder or avahi. The socket is
pinned to one interface address, which keeps the browse on the video VLAN.
"""

import socket
import struct
import time

MDNS = ("224.0.0.251", 5353)
PTR, TXT, SRV, A = 12, 16, 33, 1


def _name(buf, off):
    labels, jumped, end = [], False, off
    for _ in range(64):
        n = buf[off]
        if n == 0:
            off += 1
            break
        if n & 0xC0 == 0xC0:
            if not jumped:
                end = off + 2
            off = ((n & 0x3F) << 8) | buf[off + 1]
            jumped = True
            continue
        labels.append(buf[off + 1:off + 1 + n].decode("utf-8", "replace"))
        off += 1 + n
    return ".".join(labels), (end if jumped else off)


def _query(names_types, qid=0):
    out = struct.pack("!HHHHHH", qid, 0, len(names_types), 0, 0, 0)
    for name, qtype in names_types:
        for label in name.rstrip(".").split("."):
            b = label.encode()
            out += bytes([len(b)]) + b
        out += b"\0" + struct.pack("!HH", qtype, 1)
    return out


def _records(buf):
    """Every resource record in a response, as (name, type, value, ttl)."""
    try:
        _, flags, qd, an, ns, ar = struct.unpack("!HHHHHH", buf[:12])
    except struct.error:
        return []
    if not flags & 0x8000:
        return []  # a query, not a response
    off = 12
    for _ in range(qd):
        _, off = _name(buf, off)
        off += 4
    recs = []
    for _ in range(an + ns + ar):
        name, off = _name(buf, off)
        rtype, _, ttl, rdlen = struct.unpack("!HHIH", buf[off:off + 10])
        off += 10
        rd = buf[off:off + rdlen]
        if rtype == PTR:
            val = _name(buf, off)[0]
        elif rtype == SRV:
            pri, wt, port = struct.unpack("!HHH", rd[:6])
            val = (_name(buf, off + 6)[0], port)
        elif rtype == TXT:
            val, i = {}, 0
            while i < len(rd):
                s = rd[i + 1:i + 1 + rd[i]].decode("utf-8", "replace")
                i += 1 + rd[i]
                k, _, v = s.partition("=")
                if k:
                    val[k] = v
        elif rtype == A and rdlen == 4:
            val = socket.inet_ntoa(rd)
        else:
            val = None
        off += rdlen
        recs.append((name.lower(), rtype, val, ttl))
    return recs


def _exchange(sock, questions, wait):
    sock.sendto(_query(questions), MDNS)
    recs, end = [], time.time() + wait
    while (left := end - time.time()) > 0:
        sock.settimeout(left)
        try:
            buf, _ = sock.recvfrom(9000)
        except (socket.timeout, OSError):
            break
        try:
            recs += _records(buf)
        except (IndexError, struct.error):
            pass  # malformed packet; keep listening
    return recs


def browse(service_types, iface_ip, wait=1.5):
    """Browse e.g. ["_ndi._tcp", "_birddog._tcp"] on the interface holding iface_ip.
    Returns {service_type: [{"instance", "host", "ip", "port", "txt"}]}."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(iface_ip))
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 255)
        sock.bind((iface_ip, 0))
        types = [t.rstrip(".") + ".local" for t in service_types]
        recs = _exchange(sock, [(t, PTR) for t in types], wait)
        ptr = {}
        for name, rtype, val, ttl in recs:
            if rtype == PTR and name in types and ttl > 0:
                ptr.setdefault(name, set()).add(val)

        def table():
            srv = {n: v for n, t, v, ttl in recs if t == SRV}
            txt = {n: v for n, t, v, ttl in recs if t == TXT}
            a = {n: v for n, t, v, ttl in recs if t == A}
            return srv, txt, a

        srv, txt, a = table()
        missing = [(i, SRV) for s in ptr.values() for i in s if i.lower() not in srv]
        missing += [(i, TXT) for s in ptr.values() for i in s if i.lower() not in txt]
        if missing:  # responders that didn't volunteer SRV/TXT as additional records
            recs += _exchange(sock, missing[:30], wait / 2)
            srv, txt, a = table()
        hosts = {h for h, _ in srv.values() if h and h.lower() not in a}
        if hosts:
            recs += _exchange(sock, [(h, A) for h in list(hosts)[:30]], wait / 2)
            srv, txt, a = table()

        out = {}
        for t in service_types:
            full = t.rstrip(".") + ".local"
            items = []
            for inst in sorted(ptr.get(full, ())):
                host, port = srv.get(inst.lower(), (None, None))
                items.append({"instance": inst[:-len(full) - 1] if inst.endswith(full) else inst,
                              "host": host, "ip": a.get((host or "").lower()), "port": port,
                              "txt": txt.get(inst.lower(), {})})
            out[t] = items
        return out
    finally:
        sock.close()


if __name__ == "__main__":
    import json
    import sys
    print(json.dumps(browse(sys.argv[2:] or ["_ndi._tcp"], sys.argv[1]), indent=2))
