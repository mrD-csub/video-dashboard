#!/usr/bin/env python3
"""Save a device login in secrets.json without the password touching the screen, shell history
or a command line:
    python3 ~/video-dashboard/add_secret.py magewell 192.168.1.163 Admin
The dashboard picks it up on its next poll; no restart needed.
"""
import getpass
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
path = os.path.join(HERE, "secrets.json")
if len(sys.argv) != 4:
    sys.exit(__doc__)
kind, host, user = sys.argv[1:]
pw = getpass.getpass(f"{user}@{host} password: ")
if pw != getpass.getpass("again: "):
    sys.exit("passwords differ, nothing saved")
try:
    with open(path) as f:
        data = json.load(f)
except (OSError, ValueError):
    data = {}
entries = [e for e in data.get(kind, []) if e.get("host") != host]
entries.append({"host": host, "username": user, "password": pw})
data[kind] = entries
fd = os.open(path + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
os.write(fd, json.dumps(data, indent=2).encode())
os.close(fd)
os.replace(path + ".tmp", path)
print(f"saved {kind} login for {host}; {len(entries)} {kind} login(s) in {path}")
