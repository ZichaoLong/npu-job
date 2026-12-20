"""Host memory arbitration. kernel charges are hierarchical, never sum a tree twice."""
from pathlib import Path
import json
import os
import re
import signal
import socket
import time

GIB = 1 << 30
MIB = 1 << 20
CONFIG = Path("/etc/npu-job-host/pool.json")
ACTIVE = Path("/var/lib/npu-job-scheduler/private/node/active")
BOOT = Path("/proc/sys/kernel/random/boot_id")


def settings(policy, unit=GIB):
    cfg = dict(mode="off", account_gib=8, device_gib=64,
               pressure_margin_gib=64, critical_margin_gib=32)
    raw = policy.get("memory_policy", {})
    if not isinstance(raw, dict) or set(raw) - cfg.keys():
        raise ValueError("unknown memory policy setting")
    cfg.update(raw)
    mode = cfg.pop("mode")
    if mode not in ("off", "observe", "enforce"):
        raise ValueError("invalid memory mode")
    if any(type(n) is not int or n <= 0 for n in cfg.values()):
        raise ValueError("expected positive integer GiB values")
    if mode != "off" and not cfg["critical_margin_gib"] < cfg["pressure_margin_gib"] < policy["hard_gib"]:
        raise ValueError("invalid memory margins")
    return dict(mode=mode, **{k[:-4]: v * unit for k, v in cfg.items()})


def save(path, data):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, separators=(",", ":")) + "\n")
    tmp.replace(path)


def values(path):
    return {k: int(v) for k, v in (s.split() for s in path.read_text().splitlines())}


def sample(group):
    s = values(group / "memory.stat")
    # 'file' includes tmpfs. Locked pages can overlap anon/shmem; don't add them again.
    return dict(current=int((group / "memory.current").read_text()),
                charged=s["anon"] + s["shmem"], anon=s["anon"], shmem=s["shmem"],
                cache=max(0, s["file"] - s["shmem"]),
                dirty=s.get("file_dirty", 0) + s.get("file_writeback", 0),
                locked=s.get("unevictable", 0), reclaimed=s.get("pgsteal", 0))


def rank(rows):
    by_uid = {}
    for r in rows:
        r["extra"] = max(0, r["charged"] - r["base"])
        a = by_uid.setdefault(r["uid"], dict(uid=r["uid"], current=0, charged=0,
                                             base=0, extra=0, jobs=0))
        for k in ("current", "charged", "base", "extra"):
            a[k] += r[k]
        a["jobs"] += int(bool(r["job"]))
    accounts = sorted(by_uid.values(), key=lambda a: (-a["extra"], a["uid"]))
    for a in accounts:
        # A stale tmpfs file alone is never a reason to kill a live process.
        eligible = [r for r in rows if r["uid"] == a["uid"] and r["extra"] and
                    r["anon"] > r["base"] and not r.get("unverified")]
        if eligible:
            return accounts, max(eligible, key=lambda r: r["extra"])
    return accounts, None


def generation(item):
    return tuple(item[k] for k in ("job", "gen", "attempt", "sluid", "uid", "mask", "boot"))


def scan(pool, active, uids, cfg):
    rows, unknown = [], []
    def add(d, uid, base, lease=None):
        try:
            inode = d.stat().st_ino
            usage = sample(d)
            if d.stat().st_ino != inode:
                return
        except FileNotFoundError:
            return
        rows.append(dict(uid=uid, path=str(d), inode=inode, job=lease["job"] if lease else 0,
                         lease=generation(lease) if lease else None, base=base, **usage))
    for d in pool.iterdir():
        if not d.is_dir():
            continue
        m = re.fullmatch(r"user-([0-9]+)\.slice", d.name)
        if m and int(m[1]) in uids:
            add(d, int(m[1]), cfg["account"])
        elif d.name not in ("slurmd.service", "slurmstepd.scope"):
            unknown.append(d.name)
    scope = pool / "slurmstepd.scope"
    boot = BOOT.read_text().strip()
    live = {}
    for f in active.glob("[0-9]*"):
        try:
            lease = json.loads(f.read_text())
        except FileNotFoundError:
            continue
        if lease.get("boot") != boot:
            continue
        job, gen, attempt, sluid, uid, mask, _ = generation(lease)
        if (f.name != f"{job}-{gen}" or uid not in uids or not sluid or mask <= 0
                or job in live):
            raise ValueError("unverified allocation")
        live[job] = lease
    for d in scope.glob("job_[0-9]*"):
        j = live.get(int(d.name[4:]))
        if not j:
            unknown.append(d.name)
        else:
            add(d, j["uid"], cfg["device"] * bin(j["mask"]).count("1"), j)
    # A live lease can precede its cgroup, or briefly outlive it. Check
    # both directions, including groups which vanished during sample().
    seen = {r["job"] for r in rows if r["job"]}
    unknown.extend(f"lease_{j}" for j in sorted(live.keys() - seen))
    return rows, unknown


def identity(pid, expected, uid, subids):
    """Only real user processes in the exact account subtree. Never target helpers as root."""
    p = Path("/proc") / str(pid)
    def birth():
        return (p / "stat").read_text().rsplit(")", 1)[1].split()[19]
    start = birth()
    group = (p / "cgroup").read_text().strip()
    if not (group == expected or group.startswith(expected + "/")):
        return
    status = dict(l.split(":", 1) for l in (p / "status").read_text().splitlines() if ":" in l)
    ids = set(map(int, status["Uid"].split()))
    if 0 in ids or not all(i == uid or any(i in rng for rng in subids) for i in ids):
        return
    if start != birth() or int((p / "oom_score_adj").read_text()) == -1000:
        return
    return (start, group, int(status["PPid"]), int(status.get("RssAnon", "0").split()[0])*1024)


def victims(row, subids, min_size):
    """Pick a substantial process and its descendants. Avoid killing session managers."""
    root = Path(row["path"])
    expected = "0::/" + str(root.relative_to("/sys/fs/cgroup"))
    table = {}
    for f in root.rglob("cgroup.procs"):
        try:
            for pid in map(int, f.read_text().split()):
                try:
                    info = identity(pid, expected, row["uid"], subids)
                    if info:
                        table[pid] = info
                except (FileNotFoundError, ProcessLookupError, UnicodeError):
                    continue
        except FileNotFoundError:
            continue
    if not table:
        return []
    leader = max(table, key=lambda p: table[p][3])
    if table[leader][3] < min_size:
        return []
    selected = {leader}
    # Include peers from the same parallel worker family, not the parent shell.
    for pid, val in table.items():
        if val[2] == table[leader][2] and val[1] == table[leader][1] and val[2] > 1 and val[3] >= min_size:
            try:
                if (os.getpgid(pid) == os.getpgid(leader) and
                        os.path.samefile(f"/proc/{pid}/exe", f"/proc/{leader}/exe")):
                    selected.add(pid)
            except OSError:
                continue
    while True:
        children = {p for p, v in table.items() if v[2] in selected} - selected
        if not children:
            break
        selected.update(children)
    return [(pid, table[pid][:2]) for pid in selected]


def stop_users(row, subids, targets):
    expected = "0::/" + str(Path(row["path"]).relative_to("/sys/fs/cgroup"))
    count = 0
    for pid, record in targets:
        try:
            fd = os.pidfd_open(pid)
            try:
                now = identity(pid, expected, row["uid"], subids)
                if now and now[:2] == record:
                    signal.pidfd_send_signal(fd, signal.SIGKILL)
                    count += 1
            finally:
                os.close(fd)
        except (FileNotFoundError, ProcessLookupError):
            continue
    return count


def stop_job(row):
    job, gen, attempt, sluid, uid, mask, boot = row["lease"]
    msg = f'pressure/{gen}/{attempt}/{sluid}/{uid}/{mask}/{row["charged"]//MIB}/{row["base"]//MIB}/{int(time.monotonic())+3} {job}'
    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as control:
        control.settimeout(4)
        control.connect("/run/npu-job-scheduler/control.sock")
        control.sendall(msg.encode("ascii"))
        if control.recv(512) != b"OK":
            raise ValueError("allocation no longer eligible")
    return 1


def lease_path(pool, path):
    return re.fullmatch(r"(user-[0-9]+\.slice|slurmstepd\.scope/job_[0-9]+)",
                        str(Path(path).relative_to(pool)))


def restore(pool, state):
    ticket = state / "throttle.json"
    if not ticket.exists():
        return
    r = json.loads(ticket.read_text())
    if not lease_path(pool, r["path"]):
        raise ValueError("invalid throttle receipt")
    d = Path(r["path"])
    try:
        if d.stat().st_ino == r["inode"] and (d/"memory.high").read_text().strip() == r["limit"]:
            (d/"memory.high").write_text("max")
    except FileNotFoundError:
        pass
    ticket.unlink(missing_ok=True)


class Guard:
    def __init__(self, pool, state, policy, users, active=ACTIVE, unit=GIB, config=CONFIG):
        self.pool, self.state, self.active = pool, state, active
        self.users, self.config = users, config
        self.cfg = settings(policy, unit)
        self.hard = policy["hard_gib"] * unit
        self.since = self.until = self.cool = self.lastgrow = 0
        self.last = self.prev_max = self.last_winner = None
        self.throttled = None
        self.unmatched = {}
        self.last_skip = None
        self.uid_cache = {}
        self.refresh = 0
        restore(pool, state)

    def event(self, kind, r, **fields):
        record = dict(time=int(time.time()), action=kind, uid=r["uid"], job=r["job"],
                      charged=r["charged"], base=r["base"], extra=r["extra"], **fields)
        print("memory-policy " + json.dumps(record), flush=True)
        path = self.state/"events.json"
        history = json.loads(path.read_text()) if path.exists() else []
        save(path, (history+[record])[-128:])

    def throttle(self, r, now):
        group = Path(r["path"])
        control = group/"memory.high"
        if group.stat().st_ino != r["inode"] or control.read_text().strip() != "max":
            return
        page = os.sysconf("SC_PAGE_SIZE")
        limit = str((r["charged"] // page) * page)
        save(self.state/"throttle.json", dict(path=r["path"], inode=r["inode"], limit=limit))
        # On kernels supporting non-blocking memory.high updates, avoid
        # performing reclaim on the monitor's own thread.
        with os.fdopen(os.open(control, os.O_WRONLY | os.O_TRUNC | os.O_NONBLOCK), "w") as stream:
            stream.write(limit)
        self.throttled, self.until = r["path"], now+2
        self.event("slow", r)

    def valid(self, r):
        root = Path(r["path"])
        if (root.stat().st_ino != r["inode"] or not lease_path(self.pool, root)
                or int((self.pool/"memory.max").read_text()) != self.hard
                or sample(root)["anon"] <= r["base"]):
            return False
        if r["job"]:
            job, gen = r["lease"][:2]
            if generation(json.loads((self.active/f"{job}-{gen}").read_text())) != r["lease"]:
                return False
        if self.config:
            policy = json.loads(self.config.read_text())
            if settings(policy) != self.cfg or policy["hard_gib"]*GIB != self.hard:
                return False
        return r["uid"] in self.users()

    def reconcile(self, names, now):
        self.unmatched = {name: self.unmatched.get(name, now) for name in names}
        pending = [name for name, start in self.unmatched.items()
                   if name.startswith(("job_", "lease_")) and now-start < 3]
        return sorted(set(names) - set(pending)), sorted(pending)

    def skip(self, status, reason, row=None, *, retry=False):
        if retry:
            restore(self.pool, self.state)
            self.throttled = self.last_winner = None
            self.since = 0
            self.refresh = 0
        status["reason"] = reason
        save(self.state/"memory.json", status)
        key = (reason, row["inode"] if row else None)
        now = time.monotonic()
        if not self.last_skip or self.last_skip[0] != key or now-self.last_skip[1] >= 30:
            self.event("unresolved", row or dict(uid=0, job=0, charged=status["pool"]["charged"],
                                                 base=0, extra=0), reason=reason)
            self.last_skip = key, now
        return status

    def poll(self):
        now = time.monotonic()
        cfg = self.cfg
        pool = sample(self.pool)
        margin = self.hard - pool["charged"]
        events = values(self.pool/"memory.events.local")
        growing = self.last is not None and (pool["charged"] - self.last > min(16*MIB,cfg["critical_margin"]//16)
                                              or events["max"] > self.prev_max)
        if growing:
            self.lastgrow = now
        self.last, self.prev_max = pool["charged"], events["max"]
        hot = margin <= cfg["pressure_margin"]
        critical = margin <= cfg["critical_margin"]
        if self.throttled and (not hot or now >= self.until):
            restore(self.pool,self.state)
            self.throttled, self.cool = None, now + 1
        if now >= self.refresh or not self.uid_cache:
            self.uid_cache = self.users()
            self.refresh = now+10
        rows, unknown = scan(self.pool, self.active, self.uid_cache, cfg)
        unknown, pending = self.reconcile(unknown, now)
        accounts, candidate = rank(rows)
        if not critical or not candidate or self.last_winner != candidate["inode"]:
            self.last_winner = candidate["inode"] if candidate else None
            self.since = now if critical and candidate else 0
        elif not self.since:
            self.since = now
        status = dict(at=time.time(), mode=cfg["mode"], hard=self.hard, pool=pool,
                      pressure="critical" if critical else ("pressure" if hot else "normal"),
                      accounts=accounts, unknown=unknown, pending=pending, workloads=rows,
                      candidate=candidate["uid"] if candidate and hot else None)
        save(self.state/"memory.json",status)
        if not hot:
            self.last_skip = None
        if hot and not candidate and cfg["mode"] != "off":
            reason = "unmatched-allocation" if pending or unknown else "no-eligible-anonymous-memory"
            return self.skip(status, reason, retry=bool(self.throttled))
        if not hot or cfg["mode"] == "off" or now < self.cool:
            return status
        r = candidate
        if now-self.lastgrow > 1.5 and margin > cfg["critical_margin"]//4:
            return status
        try:
            return self.act(r, status, now, critical, margin)
        except (FileNotFoundError, ProcessLookupError):
            return self.skip(status, "target-disappeared", r, retry=True)

    def act(self, r, status, now, critical, margin):
        cfg = self.cfg
        if cfg["mode"] == "enforce" and not self.throttled:
            if not self.valid(r):
                return self.skip(status, "target-changed", r, retry=True)
            self.throttle(r,now)
        if not critical or now-self.since < (0.18 if margin <= cfg["critical_margin"]//4 else 0.5):
            return status
        if cfg["mode"] == "observe":
            self.event("would-stop",r)
            self.cool = now+5
            return status
        subids = self.uid_cache[r["uid"]]
        targets = [] if r["job"] else victims(r, subids, min(256*MIB,cfg["account"]//4))
        # Re-evaluate the winner and headroom after the expensive process walk.
        fresh = rank(scan(self.pool,self.active,self.uid_cache,cfg)[0])[1]
        if (not fresh or (fresh["inode"],fresh["lease"]) != (r["inode"],r["lease"])
                or not self.valid(r) or self.hard-sample(self.pool)["charged"] > cfg["critical_margin"]):
            return self.skip(status, "pressure-or-target-changed", r, retry=True)
        if r["job"]:
            try:
                count = stop_job(r)
            except ValueError:
                return self.skip(status, "allocation-rejected", r, retry=True)
            except OSError:
                return self.skip(status, "scheduler-unavailable", r, retry=True)
        else:
            count = stop_users(r,subids,targets)
        if not count:
            self.cool = time.monotonic()+2
            return self.skip(status, "no-verified-process", r, retry=True)
        self.event("stop",r,count=count)
        restore(self.pool,self.state)
        self.throttled, self.cool, self.since = None, time.monotonic()+2, 0
        return status
