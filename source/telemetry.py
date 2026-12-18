"""Timer-driven NPU snapshots. Keep the last hour of rates in /run only."""

from collections import Counter, defaultdict
import ctypes
import json
import os
from pathlib import Path
import pwd
import subprocess
import sys
import time

from common import RUN, publish
from settings import SITE
from adapters.cann import parse_devices

DCMI_RATE_TYPES = {"cpu": 3, "vector": 12, "npuutil": 13}
KEYS = ("core", *DCMI_RATE_TYPES)
PERIODS = (120, 480, 3600)


def dcmi_sample():
    """Run in a timed worker. Join DCMI devices to npu-smi by host physical ID."""
    dcmi = ctypes.CDLL(SITE.get("dcmi_library", "/usr/local/dcmi/libdcmi.so"))
    integer, unsigned = ctypes.c_int, ctypes.c_uint
    int_ptr, uint_ptr = ctypes.POINTER(integer), ctypes.POINTER(unsigned)
    dcmi.dcmi_init.argtypes = []
    dcmi.dcmi_get_card_list.argtypes = [int_ptr, int_ptr, integer]
    dcmi.dcmi_get_device_num_in_card.argtypes = [integer, int_ptr]
    dcmi.dcmi_get_device_logic_id.argtypes = [int_ptr, integer, integer]
    dcmi.dcmi_get_device_phyid_from_logicid.argtypes = [unsigned, uint_ptr]
    dcmi.dcmi_get_device_utilization_rate.argtypes = [integer, integer, integer, uint_ptr]
    cards, count = (integer * 64)(), integer()  # MAX_CARD_NUM in dcmi_interface_api.h
    if (
        dcmi.dcmi_init()
        or dcmi.dcmi_get_card_list(ctypes.byref(count), cards, len(cards))
        or not 0 < count.value <= len(cards)
    ):
        raise RuntimeError("DCMI card inventory unavailable")
    metrics = {name: {} for name in DCMI_RATE_TYPES}
    for card in cards[: count.value]:
        chips = integer()
        if dcmi.dcmi_get_device_num_in_card(card, ctypes.byref(chips)):
            continue
        for chip in range(chips.value):
            logic, physical = integer(), unsigned()
            if dcmi.dcmi_get_device_logic_id(
                ctypes.byref(logic), card, chip
            ) or dcmi.dcmi_get_device_phyid_from_logicid(logic.value, ctypes.byref(physical)):
                continue
            if physical.value in metrics["cpu"]:
                raise ValueError("Duplicate DCMI physical ID")
            for name, input_type in DCMI_RATE_TYPES.items():
                rate = unsigned()
                status = dcmi.dcmi_get_device_utilization_rate(card, chip, input_type, ctypes.byref(rate))
                metrics[name][physical.value] = rate.value if status == 0 and rate.value <= 100 else None
    if not metrics["cpu"]:
        raise RuntimeError("DCMI chip inventory unavailable")
    return metrics


def process_identity(pid, proc=Path("/proc")):
    directory = proc / str(pid)

    def start():
        text = (directory / "stat").read_text()
        return int(text[text.rfind(")") + 2 :].split()[19])

    def uid():
        return int(
            next(
                line for line in (directory / "status").read_text().splitlines() if line.startswith("Uid:")
            ).split()[2]
        )

    first, owner = start(), uid()
    if start() != first or uid() != owner:
        raise ProcessLookupError("PID/UID changed during NPU attribution")
    return first, owner


def user_ranges(path=Path("/etc/subuid")):
    """Resolve unambiguous subordinate UIDs, leaving ambiguous owners unknown."""
    try:
        logins = {x.pw_name: x.pw_uid for x in pwd.getpwall()}
        result = []
        for line in path.read_text().splitlines():
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            name, low, count = line.split(":")
            low, count = int(low), int(count)
            high = low + count
            if count <= 0 or low <= 0 or any(low <= u < high for u in logins.values()):
                return []
            result.append((low, high, logins.get(name)))
        result.sort(key=lambda r: r[0])
        if any(a[1] > b[0] for a, b in zip(result, result[1:])):
            return []
        return result
    except (OSError, ValueError):
        return []


def ownership(contexts, boot):
    ticks = os.sysconf("SC_CLK_TCK")
    ranges = user_ranges() if contexts else []
    users, unknown, cache = defaultdict(dict), Counter(), {}
    for pid, chip in set(contexts):
        try:
            if pid not in cache:
                start, uid = process_identity(pid)
                if start > int(boot * ticks):
                    raise ProcessLookupError("changed process")
                owner = next((u for a, b, u in ranges if a <= uid < b), uid)
                if owner is None:
                    raise KeyError("unknown owner")
                cache[pid] = pwd.getpwuid(owner).pw_name, int(boot - start / ticks)
            user, age = cache[pid]
            entry = users[chip].setdefault(user, [0, 0])
            entry[0] += 1
            entry[1] = max(entry[1], age)
        except (OSError, ValueError, IndexError, KeyError, StopIteration, OverflowError):
            unknown[chip] += 1
    return users, unknown


def read_int(name):
    try:
        return int(Path(name).read_text())
    except (ValueError, OSError):
        return None


def collect(count):
    boot = time.clock_gettime(time.CLOCK_BOOTTIME)
    output = subprocess.check_output(
        [SITE["npu_smi"], "info"],
        text=True,
        timeout=6,
        stderr=subprocess.DEVNULL,
        env=dict(os.environ, LC_ALL="C", LANG="C"),
    )
    devices, contexts = parse_devices(output)
    if set(devices) != set(range(count)):
        raise ValueError("Unexpected device inventory")
    users, unknown = ownership(contexts, boot)
    return [
        dict(
            id=i,
            core=d["core"],
            hbm_mib=d["hbm"],
            users=users[i],
            unknown=unknown[i],
            processes=unknown[i] + sum(n for n, age in users[i].values()),
        )
        for i, d in sorted(devices.items())
    ]


def read_dcmi():
    data = subprocess.check_output(
        [sys.executable, "-EsB", __file__, "--dcmi"], timeout=5, stderr=subprocess.DEVNULL
    )
    return json.loads(data)


def append(history, now, row):
    # A missing sample produces a gap, never a zero. Keep a little extra time
    # for the independent source clocks and bound length even on manual runs.
    if history and (now <= history[-1][0] or now - history[-1][0] >= 3600):
        history = []
    return ([p for p in history if p[0] > now - 3600] + [[now, row]])[-180:]


def summarize(points, index, first):
    if not points:
        return {}
    now = points[-1][0]
    result = {}
    for duration in PERIODS:
        start = now - duration
        samples = [(at, values[index]) for at, values in points if at > start]
        valid = [v for at, v in samples if v is not None]
        partial = (
            now - first < duration
            or len(valid) != len(samples)
            or any(b - a > 45 for a, b in zip([start] + [s[0] for s in samples], [s[0] for s in samples]))
        )
        result[str(duration)] = [sum(valid) / len(valid) if valid else None, partial, len(valid)]
    return result


def measure(old, count, now):
    if old.get("schema") != 2 or old.get("count") != count or now <= old.get("at", 0):
        old = {}
    previous = old.get("devices", [])
    good = dict(old.get("last", {}))
    errors = []
    try:
        devices = collect(count)
        good["smi"] = now
    except (OSError, ValueError, subprocess.SubprocessError):
        devices = previous or [
            dict(id=i, core=None, hbm_mib=None, processes=None, users={}, unknown=0) for i in range(count)
        ]
        errors.append("smi")
    try:
        extra = read_dcmi()
        for key in DCMI_RATE_TYPES:
            if set(extra[key]) != {str(i) for i in range(count)}:
                raise ValueError("Unexpected DCMI inventory")
        good["dcmi"] = now
    except (OSError, ValueError, subprocess.SubprocessError, KeyError, TypeError):
        errors.append("dcmi")
        extra = {k: {str(d["id"]): d.get("rates", {}).get(k) for d in previous} for k in DCMI_RATE_TYPES}
    first = old.get("first", {})
    history = old.get("history", {})
    for k in KEYS:
        source = "smi" if k == "core" else "dcmi"
        rows = history.setdefault(k, [])
        if source not in errors:
            rates = [d["core"] for d in devices] if k == "core" else [extra[k][str(i)] for i in range(count)]
            history[k] = append(rows, now, rates)
            if len(history[k]) == 1:
                first[k] = now
        else:
            history[k] = [p for p in rows if p[0] > now - 3600]
    for i, d in enumerate(devices):
        d["rates"] = {k: history[k][-1][1][i] if history[k] else None for k in KEYS}
        d["windows"] = {k: summarize(history[k], i, first.get(k, now)) for k in KEYS}
    return dict(
        schema=2,
        count=count,
        at=now,
        available="smi" not in errors,
        devices=devices,
        history=history,
        first=first,
        last=good,
        errors=errors,
    )


def sample():
    path = RUN / "hardware.json"
    try:
        old = json.loads(path.read_text())
    except (OSError, ValueError):
        old = {}
    result = measure(old, SITE["devices"], time.time())
    memory = {}
    for line in Path("/proc/meminfo").read_text().splitlines():
        field, value = line.split(":", 1)
        if field in ("MemTotal", "MemAvailable"):
            memory[field] = int(value.split()[0]) * 1024
    result.update(
        memory=memory,
        cpu_total=os.cpu_count(),
        load_1m=os.getloadavg()[0],
        pool_limit_bytes=None,
        pool_used_bytes=None,
    )
    if SITE["resource_pool"] == "shared":
        result["pool_limit_bytes"] = read_int("/sys/fs/cgroup/user.slice/memory.max")
        result["pool_used_bytes"] = read_int("/sys/fs/cgroup/user.slice/memory.current")
    publish(path, json.dumps(result, allow_nan=False, separators=(",", ":")))


if __name__ == "__main__":
    if sys.argv[1:] == ["--dcmi"]:
        print(json.dumps(dcmi_sample()))
    else:
        sample()
