"""Optional, local resource feed. The site publisher sends one public snapshot."""

import json
import math
import socket
import stat
import struct
import threading
import time
from pathlib import Path

FIELDS = (
    "cpu memory read write project soft hard deadline scratch limit nfs ext_rx ext_tx int_rx int_tx"
).split()
SOURCES = "memory io net scratch nfs project".split()
_lock = threading.Lock()
_cached = {}


def number(n):
    if n is not None and (type(n) not in (int, float) or not math.isfinite(n) or n < 0):
        raise ValueError("invalid metric")
    return n


def label(text):
    if not isinstance(text, str) or not text.isprintable() or not 1 <= len(text) <= 64:
        raise ValueError("invalid label")
    return text


def project(data, display_name_label=None):
    """Allow only public columns, even when the publisher has extra fields."""
    if data == {"version": 1, "pending": True}:
        return {"pending": True}
    if type(data["version"]) is not int or data["version"] != 1 or len(data["accounts"]) > 10000:
        raise ValueError("invalid feed")
    rows = []
    for r in data["accounts"]:
        row = {k: number(r.get(k)) for k in FIELDS}
        row.update(
            name=label(r["name"]),
            active=r.get("active") is True,
            devices=[number(d) for d in r["devices"]] if r.get("devices") is not None else None,
        )
        if display_name_label:
            # A missing or malformed optional name must not hide resource readings.
            value = r.get("display_name")
            if isinstance(value, str) and value.isprintable() and 1 <= len(value.strip()) <= 64:
                row["display_name"] = value.strip()
        rows.append(row)
    if not number(data["at"]):
        raise ValueError("missing timestamp")
    result = dict(
        at=data["at"],
        accounts=rows,
        nic=[number(n) for n in data.get("nic", [])[:2]],
        times={k: number(data.get("times", {}).get(k)) for k in SOURCES},
        stale=[k for k in SOURCES if k in data.get("stale", [])],
        volumes=[
            dict(name=label(v["name"]), free=number(v["free"]), total=number(v["total"]))
            for v in data.get("volumes", [])
        ],
    )
    if display_name_label:
        result["display_name_label"] = display_name_label
    return result


def resource_snapshot(path, display_name_label=None):
    # Bound waits and client fan-out. The web service never accepts a path
    # or a command from a request, and cannot access the private collector.
    with _lock:
        key = (path, display_name_label)
        cache = _cached.get(key)
        if cache and time.monotonic() - cache[0] < 1:
            if cache[1] is None:
                raise ValueError("temporarily unavailable")
            return cache[1]
        _cached[key] = (time.monotonic(), None)
        info = Path(path).lstat()
        if info.st_uid != 0 or not stat.S_ISSOCK(info.st_mode):
            raise ValueError("invalid resource source")
        with socket.socket(socket.AF_UNIX) as conn:
            conn.settimeout(1.5)
            conn.connect(path)
            peer = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
            if struct.unpack("3i", peer)[1]:
                raise ValueError("invalid publisher")
            with conn.makefile("rb") as stream:
                line = stream.readline(1024 * 1024)
        if not line.endswith(b"\n"):
            raise ValueError("invalid resource frame")
        result = project(json.loads(line), display_name_label)
        _cached[key] = (time.monotonic(), result)
        return result
