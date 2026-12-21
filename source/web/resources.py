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
SOURCES = "cpu memory io net devices scratch nfs project".split()
QUOTA_STATES = ("normal", "unlimited", "near", "soft", "expired", "hard", "unset", "unknown")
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


def sources(values):
    """Allow only known source identifiers, without repeating publisher text."""
    return [k for k in SOURCES if k in values] if isinstance(values, list) else []


def source_status(data, columns):
    raw = data.get("extra_sources")
    names = {c["source"] for c in columns} - {"scratch"}
    if isinstance(raw, dict) and "guard" in raw:
        names.add("guard")
    status = {}
    for key in sorted(names):
        stamp = raw.get(key) if isinstance(raw,dict) else None
        status[key] = None
        if not isinstance(stamp,dict):
            continue
        try:
            at = number(stamp.get("at"))
            # Subsystems can finish sampling just after a frame starts.
            if at and -1 <= data["at"]-at <= 10:
                status[key] = dict(at=at, partial=stamp.get("partial") is True)
        except (ValueError,TypeError,OverflowError):
            pass
    return status


def pairs(row, columns, status, pool=False):
    """Never look up a configured key in the account's top-level fields."""
    raw = row.get("extras")
    result = {}
    for c in columns:
        if pool and not c["pool"] or status.get(c["source"], True) is None:
            continue
        pair = raw.get(c["key"]) if isinstance(raw, dict) else None
        if not isinstance(pair, list) or len(pair) != 2:
            continue
        try:
            used, cap = map(number, pair)
            if used is not None and cap and math.isfinite(max(used,cap)*c["scale"]):
                result[c["key"]] = [used,cap]
        except (ValueError,OverflowError):
            pass
    return result


def project(data, display_name_label=None, columns=()):
    """Allow only public columns, even when the publisher has extra fields."""
    if data == {"version": 1, "pending": True}:
        return {"pending": True}
    if type(data["version"]) is not int or data["version"] != 1 or len(data["accounts"]) > 10000:
        raise ValueError("invalid feed")
    if not number(data["at"]):
        raise ValueError("missing timestamp")
    status = source_status(data, columns)
    guard = status.get("guard", True) is not None
    rows = []
    for r in data["accounts"]:
        row = {k: number(r.get(k)) for k in FIELDS}
        row.update(
            name=label(r["name"]),
            active=r.get("active") is True,
            devices=[number(d) for d in r["devices"]] if r.get("devices") is not None else None,
        )
        for k in ("protected_gib", "extra_gib", "resident_gib"):
            if guard and k in r:
                try:
                    row[k] = number(r[k])
                except (ValueError,OverflowError):
                    pass
        if columns:
            row["extras"] = pairs(r, columns, status)
        if r.get("quota_state") in QUOTA_STATES:
            row["quota_state"] = r["quota_state"]
        if type(r.get("scratch_warning")) is bool:
            row["scratch_warning"] = r["scratch_warning"]
        if "partial" in r:
            row["partial"] = sources(r["partial"])
        if display_name_label:
            # A missing or malformed optional name must not hide resource readings.
            value = r.get("display_name")
            if isinstance(value, str) and value.isprintable() and 1 <= len(value.strip()) <= 64:
                row["display_name"] = value.strip()
        rows.append(row)
    result = dict(
        at=data["at"],
        accounts=rows,
        nic=[number(n) for n in data.get("nic", [])[:2]],
        times={k: number(data.get("times", {}).get(k)) for k in SOURCES},
        stale=sources(data.get("stale")),
        partial=sources(data.get("partial")),
        pending_sources=sources(data.get("pending_sources")),
        volumes=[
            dict(name=label(v["name"]), free=number(v["free"]), total=number(v["total"]),
                 **({"detail": True} if v.get("detail") is True else {}))
            for v in data.get("volumes", [])
        ],
    )
    mem = data.get("pool")
    if not isinstance(mem,dict):
        mem = {}
    pool = {}
    if (guard and mem.get("pressure") in ("normal","pressure","critical")
            and mem.get("mode") in ("observe","enforce","off")):
        try:
            used, hard = number(mem.get("used")), number(mem.get("hard"))
            if used is not None and hard:
                pool.update(pressure=mem["pressure"],mode=mem["mode"],used=used,hard=hard)
        except (ValueError,OverflowError):
            pass
    if status:
        result["extra_sources"] = status
    if columns:
        result["resource_columns"] = columns
        pool["extras"] = pairs(mem, columns, status, pool=True)
    if pool:
        result["pool"] = pool
    if display_name_label:
        result["display_name_label"] = display_name_label
    window = data.get("active_window_seconds")
    if type(window) is int and 0 <= window <= 3600:
        result["active_window_seconds"] = window
    return result


def resource_snapshot(path, display_name_label=None, columns=()):
    # Bound waits and client fan-out. The web service never accepts a path
    # or a command from a request, and cannot access the private collector.
    with _lock:
        key = (path, display_name_label, json.dumps(columns, sort_keys=True))
        cache = _cached.get(key)
        if cache and time.monotonic() < cache[0]:
            if cache[1] is None:
                raise ValueError("temporarily unavailable")
            return cache[1]
        _cached[key] = (time.monotonic() + 1, None)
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
        result = project(json.loads(line), display_name_label, columns)
        # A pending response should not delay a newly arrived first sample.
        _cached[key] = (time.monotonic() + (0.15 if result.get("pending") else 1), result)
        return result
