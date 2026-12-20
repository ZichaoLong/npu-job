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
    cfg = dict(mode="off", account_fallback=False, account_gib=8, device_gib=64,
               pressure_margin_gib=64, critical_margin_gib=32)
    raw = policy.get("memory_policy", {})
    if not isinstance(raw, dict) or set(raw) - cfg.keys():
        raise ValueError("unknown memory policy setting")
    cfg.update(raw)
    mode = cfg.pop("mode")
    fallback = cfg.pop("account_fallback")
    if type(fallback) is not bool:
        raise ValueError("account_fallback must be a boolean")
    if mode not in ("off", "observe", "enforce"):
        raise ValueError("invalid memory mode")
    if any(type(n) is not int or n <= 0 for n in cfg.values()):
        raise ValueError("expected positive integer GiB values")
    if mode != "off" and not cfg["critical_margin_gib"] < cfg["pressure_margin_gib"] < policy["hard_gib"]:
        raise ValueError("invalid memory margins")
    return dict(mode=mode, account_fallback=fallback, **{k[:-4]: v * unit for k, v in cfg.items()})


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
                unknown.append(d.name)
                return
        except FileNotFoundError:
            unknown.append(d.name)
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
        return (p / "stat").read_bytes().rsplit(b")", 1)[1].split()[19].decode("ascii")
    start = birth()
    group = (p / "cgroup").read_text().strip()
    if not (group == expected or group.startswith(expected + "/")):
        return
    if group.endswith(("/init.scope", "/dbus.service", "/dbus.socket", "/dbus-broker.service")):
        return
    status = dict(l.split(":", 1) for l in (p / "status").read_text(errors="replace").splitlines() if ":" in l)
    ids = set(map(int, status["Uid"].split()))
    if 0 in ids or status.get("Name","").strip() in {"systemd", "(sd-pam)", "dbus-daemon", "dbus-broker"}:
        return
    if not ids or not all(i == uid or any(i in rng for rng in subids) for i in ids):
        raise ValueError("ambiguous process owner")
    if start != birth() or int((p / "oom_score_adj").read_text()) == -1000:
        return
    return (start, group, int(status["PPid"]), int(status.get("RssAnon", "0").split()[0])*1024)


def target_id(r):
    return r["uid"], r["path"], r["inode"], r["lease"]


def processes(row, subids):
    """Enumerate one verified user slice. A partial traversal cannot justify escalation."""
    root = Path(row["path"])
    expected = "0::/" + str(root.relative_to("/sys/fs/cgroup"))
    table = {}
    def failed(err):
        raise err
    for directory, _, _ in os.walk(root, onerror=failed):
        for pid in map(int, (Path(directory)/"cgroup.procs").read_text().split()):
            try:
                info = identity(pid, expected, row["uid"], subids)
                if info:
                    table[pid] = info
            except (FileNotFoundError, ProcessLookupError):
                continue
    return table


def select(table, min_size):
    """A process or a related worker family, never a sum of unrelated small processes."""
    groups = {}
    for pid, (_, group, parent, rss) in table.items():
        key = pid
        if parent > 1 and rss:
            try:
                exe = os.stat(f"/proc/{pid}/exe")
                key = (parent, group, os.getpgid(pid), exe.st_dev, exe.st_ino)
            except (FileNotFoundError, ProcessLookupError, PermissionError):
                pass
        groups.setdefault(key, set()).add(pid)
    def size(group):
        return sum(table[p][3] for p in group)
    chosen = max(groups.values(), key=size, default=set())
    if size(chosen) < min_size:
        return set()
    children = {}
    for p, info in table.items():
        children.setdefault(info[2], []).append(p)
    pending = list(chosen)
    while pending:
        for p in children.get(pending.pop(), ()):
            if p not in chosen:
                chosen.add(p)
                pending.append(p)
    return chosen


def targets(table, chosen):
    return [(pid, table[pid][:2]) for pid in sorted(chosen)]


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
        self.attempts = self.ineffective = 0
        self.followup = None
        self.fallback_until = {}
        history = state/"events.json"
        if history.exists():
            for e in json.loads(history.read_text()):
                if e.get("scope") == "account" and e["action"] == "stop":
                    delay = max(0, min(60, 60 - (time.time()-e["time"])))
                    self.fallback_until[e["uid"]] = time.monotonic() + delay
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
        save(self.state/"throttle.json", dict(path=r["path"], inode=r["inode"], limit=limit,
                                             uid=r["uid"], lease=r["lease"]))
        # On kernels supporting non-blocking memory.high updates, avoid
        # performing reclaim on the monitor's own thread.
        with os.fdopen(os.open(control, os.O_WRONLY | os.O_TRUNC | os.O_NONBLOCK), "w") as stream:
            stream.write(limit)
        self.throttled, self.until = target_id(r), now+2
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
        return (r["uid"] > 0 and self.users().get(r["uid"]) == self.uid_cache[r["uid"]]
                and (r["job"] or root.name == f'user-{r["uid"]}.slice'))

    def reconcile(self, names, now):
        self.unmatched = {name: self.unmatched.get(name, now) for name in names}
        pending = [name for name, start in self.unmatched.items()
                   if name.startswith(("job_", "lease_")) and now-start < 3]
        return sorted(set(names) - set(pending)), sorted(pending)

    def skip(self, status, reason, row=None, *, retry=False):
        if retry:
            restore(self.pool, self.state)
            self.throttled = self.last_winner = None
            self.since = self.attempts = self.ineffective = 0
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
        if now >= self.refresh or not self.uid_cache:
            self.uid_cache = self.users()
            self.refresh = now+10
        rows, unknown = scan(self.pool, self.active, self.uid_cache, cfg)
        unknown, pending = self.reconcile(unknown, now)
        accounts, candidate = rank(rows)
        winner = target_id(candidate) if candidate and not (unknown or pending) else None
        if self.followup and now >= self.followup[0]:
            _, old = self.followup
            current = next((r for r in rows if target_id(r) == target_id(old)), None)
            remaining = current["charged"] if current else None
            if (self.last_winner == target_id(old) and remaining is not None
                    and old["charged"] - remaining >= min(256*MIB, cfg["account"]//4)):
                self.attempts = self.ineffective = 0
            self.event("after", old, remaining=remaining, pressure=critical,
                       delta=old["charged"]-remaining if remaining is not None else None)
            self.followup = None
        if self.throttled and (not hot or winner != self.throttled or now >= self.until):
            restore(self.pool, self.state)
            if winner == self.throttled and hot:
                self.cool = max(self.cool, now + 1)
            self.throttled = None
        if (not critical or not winner or self.last_winner != winner or
                (margin > cfg["critical_margin"]//4 and now-self.lastgrow > 1.5)):
            self.attempts = self.ineffective = 0
            self.since = now if critical and winner else 0
        self.last_winner = winner if critical else None
        status = dict(at=time.time(), mode=cfg["mode"], hard=self.hard, pool=pool,
                      account_fallback=cfg["account_fallback"],
                      pressure="critical" if critical else ("pressure" if hot else "normal"),
                      accounts=accounts, unknown=unknown, pending=pending, workloads=rows,
                      candidate=candidate["uid"] if candidate and hot else None)
        save(self.state/"memory.json",status)
        if not hot:
            self.last_skip = None
        if hot and not winner and cfg["mode"] != "off":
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
        except (ValueError, KeyError, OSError):
            return self.skip(status, "verification-failed", r, retry=True)

    def act(self, r, status, now, critical, margin):
        cfg = self.cfg
        if cfg["mode"] == "enforce" and not self.throttled:
            if not self.valid(r):
                return self.skip(status, "target-changed", r, retry=True)
            self.throttle(r,now)
            if self.throttled != target_id(r):
                return self.skip(status, "unowned-throttle", r, retry=True)
        if not critical or now-self.since < (0.18 if margin <= cfg["critical_margin"]//4 else 0.5):
            return status
        if cfg["mode"] == "observe":
            self.event("would-stop",r)
            self.cool = now+5
            return status
        uid = r["uid"]
        subids = self.uid_cache[uid]
        scope = "job"
        minimum = min(256*MIB, cfg["account"]//4)
        if not r["job"]:
            table = processes(r, subids)
            chosen = select(table, minimum)
            # Broad action is restricted to the leading account, repeated
            # failures and substantial, attributable anonymous memory.
            def eligible(row, accounts, procs):
                return (cfg["account_fallback"] and self.attempts >= 2 and
                        now-self.since >= 1 and now >= self.fallback_until.get(uid, 0) and
                        accounts[0]["uid"] == uid and row["anon"] >= row["base"] + minimum and
                        sum(v[3] for v in procs.values()) >= max(minimum, row["anon"]//2))
            # A newly identifiable family gets a precise attempt even
            # after several scans could not find a target.
            if (not chosen or self.ineffective >= 2) and eligible(r, status["accounts"], table):
                chosen, scope = set(table), "account"
            elif chosen:
                scope = "family"
            elif table and sum(v[3] for v in table.values()) >= max(minimum, r["anon"]//2):
                scope = "unresolved"
            else:
                return self.skip(status, "no-verified-process", r, retry=True)
            again = processes(r, subids)
            if scope == "account":
                stable = set(again) == chosen and (self.ineffective >= 2 or not select(again, minimum))
            else:
                stable = select(again, minimum) == chosen
            if not stable or any(again[p][:3] != table[p][:3] for p in chosen):
                return self.skip(status, "process-set-changed", r, retry=True)
        rows, unknown = scan(self.pool, self.active, self.uid_cache, cfg)
        accounts, fresh = rank(rows)
        ticket = json.loads((self.state/"throttle.json").read_text())
        if (unknown or not fresh or target_id(fresh) != target_id(r) or not self.valid(r)
                or ticket["inode"] != fresh["inode"] or ticket["path"] != fresh["path"]
                or (Path(fresh["path"])/"memory.high").read_text().strip() != ticket["limit"]
                or self.hard-sample(self.pool)["charged"] > cfg["critical_margin"]
                or (scope == "account" and not eligible(fresh, accounts, again))):
            return self.skip(status, "pressure-or-target-changed", r, retry=True)
        if scope == "unresolved":
            self.ineffective = 0
            self.attempts += 1
            self.cool = time.monotonic()+.45
            return self.skip(status, "no-verified-family", r)
        if r["job"]:
            try:
                count = stop_job(r)
            except ValueError:
                return self.skip(status, "allocation-rejected", r, retry=True)
            except OSError:
                return self.skip(status, "scheduler-unavailable", r, retry=True)
        else:
            count = stop_users(r, subids, targets(again, chosen))
        if not count:
            self.cool = time.monotonic()+2
            return self.skip(status, "no-verified-process", r, retry=True)
        self.event("stop", fresh, count=count, scope=scope, attempts=self.attempts)
        restore(self.pool, self.state)
        after = time.monotonic()
        self.followup = after+1, fresh
        if scope == "account":
            self.fallback_until[uid] = after+60
            self.attempts = self.ineffective = 0
        elif scope == "family":
            self.ineffective += 1
            self.attempts = self.ineffective
        self.throttled, self.cool = None, after+2
        return status
