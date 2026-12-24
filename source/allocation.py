"""Read the calling task's grant without touching accelerators or their runtime."""
import json
import os
from pathlib import Path
import pwd
import re
import stat
import subprocess
import time

from settings import SITE, current_epoch
from status_data import read_queue
from unified import ROOT, membership, task_job

GRANTS = Path("/var/lib/npu-job-scheduler/grants")


def grant(native):
    # The expiry checked by slurmctld is for starting a job, not its end time.
    fd = os.open(GRANTS / str(int(native)), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd) as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid or info.st_mode & 0o022:
            raise ValueError("untrusted allocation record")
        uid, restart, bits, _, attempt = stream.read(256).split()
    mask = int(bits, 16)
    if int(uid) != os.getuid() or not 0 < mask < 1 << SITE["devices"]:
        raise ValueError("allocation identity mismatch")
    return dict(job=str(native), generation=int(restart), attempt=int(attempt),
                devices=[i for i in range(SITE["devices"]) if mask & (1 << i)])


def identity():
    path = membership("self")
    job = task_job(path, SITE)
    if job is None:
        raise ValueError("仅限 Slurm 作业内查询 / run inside a Slurm job")
    epoch = current_epoch()
    data = grant(job)
    if current_epoch() != epoch:
        raise ValueError("scheduler epoch changed, retry")
    key = [SITE["cluster"], epoch, SITE["node"], job, data["generation"], data["attempt"]]
    return dict(data, schema=1, allocation_id="/".join(map(str, key)), epoch=epoch,
                cluster=SITE["cluster"], node=SITE["node"]), path


def step_devices(step, hosts):
    # Only a single node with a matching typed GRES or all allocated resources
    # yields an exact step set. Task bindings may further restrict a process.
    tres = step["tres"]
    match = re.search(r"(?:^|,)gres/npu=(\d+)(?:,|$)", tres["allocation"])
    if not match:
        return None
    count = int(match[1])
    parts = (tres.get("per", {}).get("node") or "").split(",")
    if count == len(hosts) and not any(part.startswith("gres/npu:") and
                                       not re.fullmatch(r"gres/npu:\d+",part) for part in parts):
        return hosts
    ids = sorted(int(m[1]) for part in parts
                 if (m := re.fullmatch(r"gres/npu:id(\d+):1", part)))
    if len(set(ids)) == len(ids) == count and set(ids) <= set(hosts):
        return ids
    return None


def step_info(data, path):
    sid, task = re.search(r"/step_([^/]+)/user/task_([^/]+)", path).groups()
    step = dict(id=sid, task_id=task, host_devices=None, source="unknown",
                task_host_devices=None)
    if sid == "batch":
        step.update(host_devices=data["devices"], source="batch_grant")
    elif sid.isdecimal():
        native = data["job"]
        try:
            result = subprocess.run([Path(SITE["client_bin"]) / "scontrol", "--json", "show",
                                     "step", native], capture_output=True, timeout=2, check=True)
            for item in json.loads(result.stdout)["steps"]:
                if (item["id"] == native + "." + sid and item["user"] == pwd.getpwuid(os.getuid()).pw_name
                        and item["cluster"] == data["cluster"] and item["nodes"] == data["node"]
                        and "RUNNING" in item["state"]):
                    devices = step_devices(item, data["devices"])
                    if devices is not None:
                        step.update(host_devices=devices, source="slurm_step")
                    break
        except (OSError, ValueError, KeyError, TypeError, AttributeError, subprocess.SubprocessError):
            pass
    return step


def limits(path, count):
    cpu = dict(affinity=sorted(os.sched_getaffinity(0)), exclusive=None, quotas=[])
    memory = dict(protection_bytes=None, effective_max_bytes=None, max_scope=None,
                  policy_mode=None, scope=SITE["resource_pool"])
    directory = ROOT / path.lstrip("/")
    if ROOT not in directory.parents or ".." in directory.parts:
        raise ValueError("unexpected task path")
    while directory != ROOT:
        for name in ("cpu.max", "memory.max"):
            try:
                value = (directory / name).read_text().split()
                if value[0] == "max":
                    continue
                scope = str(directory.relative_to(ROOT))
                if name == "cpu.max":
                    cpu["quotas"].append(dict(scope=scope, quota_us=int(value[0]), period_us=int(value[1])))
                elif memory["effective_max_bytes"] is None or int(value[0]) < memory["effective_max_bytes"]:
                    memory.update(effective_max_bytes=int(value[0]), max_scope=scope)
            except (OSError, ValueError, IndexError):
                continue
        directory = directory.parent
    if SITE["resource_pool"] == "shared":
        try:
            cfg = json.loads(Path("/etc/npu-job-host/pool.json").read_bytes())["memory_policy"]
            memory["policy_mode"] = cfg["mode"]
            if cfg["mode"] == "enforce" and type(cfg["device_gib"]) is int and cfg["device_gib"] > 0:
                memory["protection_bytes"] = count * cfg["device_gib"] * (1 << 30)
        except (OSError, KeyError, ValueError, TypeError):
            pass
    return cpu, memory


def state(data):
    try:
        snap = read_queue(local=True)
        if (snap["epoch"] != data["epoch"] or snap["cluster"] != data["cluster"]
                or snap["node"] != data["node"] or not 0 <= time.time() - snap["at"] <= 8):
            return None, None
        for row in snap["jobs"]:
            if (str(row["native"]) == data["job"] and row["uid"] == os.getuid()
                    and row["active_generation"] == data["generation"]
                    and row["attempt"] == data["attempt"] and row["state"] in ("starting", "running", "saving", "ending")
                    and row["mask"] == sum(1 << i for i in data["devices"])):
                return snap, row
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None, None


def termination_info(row, grace):
    # The scheduler can retain the previous notice until the next start
    # acknowledgement, or after a withdrawn handoff. Only expose live returns.
    active = row["state"] in ("saving", "ending")
    return dict(active=active, grace_seconds=grace,
                notice=(row["notice_status"] or None) if active else None,
                reason=(row["reason"] or None) if active else None,
                deadline=row["deadline"] if active and row["deadline"] >= 0 else None,
                notice_at=row["notice_at"] if active and row["notice_at"] >= 0 else None)


def allocation():
    data, path = identity()
    step = step_info(data, path)
    cpu, memory = limits(path, len(data["devices"]))
    snap, row = state(data)
    if (data, path) != identity():
        raise ValueError("allocation changed, retry")
    partial = []
    if step["host_devices"] is None:
        partial.append("step.host_devices")
    timing = termination = None
    if row:
        timing = dict(limit_kind="unlimited" if row["hard"] < 0 else "finite",
                      remaining_seconds=row["budget"],
                      guarantee_kind=("pending" if row["state"]=="starting" else "loan" if row["loan"] else
                                      "until_release" if row["tier"]==1 else "timed"),
                      guarantee_remaining_seconds=None if row["state"] == "starting" else row["remaining"],
                      loan=row["loan"], state=row["state"])
        termination = termination_info(row, snap["rules"]["grace"])
    else:
        partial.append("scheduler_snapshot")
    return dict(schema=1, observed_at=time.time(), snapshot_at=snap["at"] if snap else None,
                job=dict(id=row["key"] if row else None, native_id=int(data["job"]), epoch=data["epoch"],
                         cluster=data["cluster"], node=data["node"]),
                allocation=dict(id=data["allocation_id"], generation=data["generation"], attempt=data["attempt"],
                                host_devices=data["devices"], source="scheduler_grant"),
                step=step, cpu=cpu, memory=memory, time=timing, termination=termination,
                runtime=dict(probed=False, device_map=None), partial=partial)


def display(view):
    job, alloc, step = view["job"], view["allocation"], view["step"]
    print("Job", job["id"] or job["native_id"], "·", job["node"], "· Step", step["id"],
          "· Generation", alloc["generation"], "· Attempt", alloc["attempt"])
    print("作业设备 / Host devices", alloc["host_devices"])
    print("作业步 / Step devices", step["host_devices"] if step["host_devices"] is not None else "未知 / unknown")
    if view["time"]:
        t = view["time"]
        print("用户时限剩余", "不限" if t["limit_kind"] == "unlimited" else f'{t["remaining_seconds"]:.0f}s')
    print("授权不代表设备空闲。需要打开设备核对应用编号时用 npu-job devices。")
