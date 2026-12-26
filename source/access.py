"""Standalone access modes. No driver opens, runtime initialization or service restarts."""
from contextlib import contextmanager
import fcntl
import grp
import hashlib
import json
import os
from pathlib import Path
import pwd
import re
import stat
import struct
import subprocess
import time

from adapters.cann import device_paths, uda_devices
from common import BASE, BIN, RUN, dispatch_lock, publish
from settings import SITE, CONFIG
from product import VERSION

REGISTRY = Path("/var/lib/npu-job-installer")
PRIVATE = BASE / "private"
STATE = PRIVATE / "access.json"
MARK = BASE / "admission/access"
GATE = MARK.with_name("maintenance")
CONTROL = PRIVATE / "control.json"
GROUP = "npu-job-device"
BOOT = Path("/proc/sys/kernel/random/boot_id")


def need(test, why):
    if not test:
        raise ValueError(why)


def read(path):
    s = path.lstat()
    need(stat.S_ISREG(s.st_mode) and not s.st_uid and not s.st_mode & 0o022,
         f"unprotected state: {path}")
    return json.loads(path.read_text())


def store(value):
    publish(STATE, json.dumps(value, sort_keys=True) + "\n", 0o600)


def initialize():
    if not STATE.exists() and not MARK.exists():
        store(dict(schema=1, mode="scheduled", roster={}, applied={}, boot=None, require_shared=False))
    state = read(STATE)
    need(state["mode"] == "scheduled" and not state["applied"] and not state.get("pending"),
         "return to scheduled mode before installation")
    if not MARK.exists():
        publish(MARK, "scheduled\n")
    need(MARK.read_text() == "scheduled\n", "inconsistent access mode")


def marker():
    try:
        text = MARK.read_text()
        if text in ("scheduled\n", "direct\n"):
            return text.strip()
    except OSError:
        pass
    return "blocked"


def scheduled():
    # Also checked inside the dispatch and node locks. Lua checks the same marker.
    if marker() != "scheduled" or (PRIVATE/"replacement.pending").exists():
        return False
    try:
        s = read(STATE)
        if (s["schema"] != 1 or s["mode"] != "scheduled" or s["applied"] != {}
                or s.get("pending") or SITE["direct_owners"]):
            return False
        gid = grp.getgrnam(GROUP).gr_gid
        return all(not acl_users(p, gid) for p in device_paths(SITE))
    except (OSError, KeyError, ValueError, TypeError):
        return False


def identity(name):
    need(re.fullmatch(r"[a-z_][a-z0-9_-]{0,30}", name), "invalid login name")
    try:
        u = pwd.getpwnam(name)
        need(1000 <= u.pw_uid != 65534 and u.pw_name == pwd.getpwuid(u.pw_uid).pw_name == name
             and Path(u.pw_shell).name not in ("false", "nologin") and name != "HwHiAiUser",
             f"expected a unique developer identity: {name}")
        return u.pw_uid
    except KeyError as exc:
        raise ValueError(f"unknown identity: {name}") from exc


def identities(roster):
    need(len(set(roster.values())) == len(roster), "ambiguous account UIDs")
    for name, uid in roster.items():
        need(identity(name) == uid, f"UID changed: {name}")


def job_gid():
    g = grp.getgrnam(GROUP)
    need(not g.gr_mem and not any(u.pw_gid == g.gr_gid for u in pwd.getpwall()),
         "the job device group has permanent members")
    return g.gr_gid


def acl_users(path, gid):
    """Linux POSIX ACL xattr, numeric IDs only. Check every non-user entry too."""
    meta = os.lstat(path)
    need(stat.S_ISCHR(meta.st_mode) and pwd.getpwuid(meta.st_uid).pw_name in ("root", "HwHiAiUser"),
         f"unexpected device type/owner: {path}")
    raw = os.getxattr(path, "system.posix_acl_access", follow_symlinks=False)
    need(raw[:4] == b"\x02\0\0\0" and len(raw) % 8 == 4, f"unsupported ACL on {path}")
    fixed, users = [], set()
    for tag, perm, ident in struct.iter_unpack("<HHI", raw[4:]):
        if tag == 2:
            need(perm == 6 and ident not in users, f"unexpected user ACL on {path}")
            users.add(ident)
        else:
            fixed.append((tag, perm, ident))
    none = 0xffffffff
    need(fixed == [(1, 6, none), (4, 0, none), (8, 6, gid), (16, 6, none), (32, 0, none)],
         f"unexpected job/group ACL on {path}")
    return users


def verify_acls(site, applied):
    gid = job_gid()
    for path in device_paths(site):
        need(acl_users(path, gid) == set(applied.values()), f"device ACL drift: {path}")


def replace_acls(site, allowed, target):
    gid = job_gid()
    paths = device_paths(site)
    before = {p: acl_users(p, gid) for p in paths}
    need(all(u in allowed for u in before.values()), "unrecognized device permissions")
    for p, current in before.items():
        if current == set(target.values()):
            continue
        need(acl_users(p, gid) == current, f"concurrent ACL change: {p}")
        text = ["u::rw-"] + [f"u:{uid}:rw-" for uid in sorted(target.values())]
        text += ["g::---", f"g:{gid}:rw-", "m::rw-", "o::---"]
        subprocess.run(["/usr/bin/setfacl", "--set", ",".join(text), p], check=True, timeout=5)
        need(acl_users(p, gid) == set(target.values()), f"ACL write failed: {p}")
    verify_acls(site, target)


def own_access(uid):
    # The service only answers for SO_PEERCRED. No roster or stale grant on the wire.
    try:
        s = read(STATE)
        applied = s["applied"]
        mode = marker()
        if mode == "blocked" or mode != s["mode"] or s.get("pending"):
            return "unknown"
        if mode == "direct":
            need(s["boot"] == BOOT.read_text().strip() and applied == s["roster"], "reconfirm direct mode")
        else:
            need(not applied, "inconsistent grant")
        gid = grp.getgrnam(GROUP).gr_gid
        if not all(acl_users(p, gid) == set(applied.values()) for p in device_paths(SITE)):
            return "unknown"
        if uid not in applied.values():
            return "denied"
        return "allowed" if applied.get(pwd.getpwuid(uid).pw_name) == uid else "unknown"
    except (OSError, ValueError, TypeError, KeyError):
        return "unknown"


def idle(site, names=None, after=0):
    """Fail closed on stale driver data. Include inherited descriptors and subordinate UIDs."""
    from telemetry import user_ranges
    record = read(RUN / "hardware.json")
    rows = record["devices"]
    at = record["last"]["smi"]
    need(record["available"] and at >= after and 0 <= time.time() - at <= 50
         and sorted(r["id"] for r in rows) == list(range(site["devices"])),
         "wait for a fresh complete hardware sample")
    for row in rows:
        need(not row["unknown"] and row["processes"] == sum(n for n, age in row["users"].values()),
             "unattributed device use")
        need(not row["processes"] if names is None else not set(row["users"]).intersection(names),
             f'driver still reports processes on Device {row["id"]}')
    ids = set((names or {}).values())
    ranges = user_ranges()
    if names and Path("/etc/subuid").exists() and Path("/etc/subuid").read_text().strip():
        need(ranges, "ambiguous subordinate UID mapping")
    nodes = {os.lstat(path).st_rdev for path in device_paths(site)}
    for proc in Path("/proc").glob("[0-9]*"):
        try:
            if names is not None:
                line = next(s for s in (proc/"status").read_text().splitlines() if s.startswith("Uid:"))
                uids = set(map(int, line.split()[1:]))
                if not (ids & uids or any(a <= u < b and owner in ids for a,b,owner in ranges for u in uids)):
                    continue
            for fd in (proc/"fd").iterdir():
                try:
                    info = fd.stat()
                except FileNotFoundError:
                    continue
                need(not stat.S_ISCHR(info.st_mode) or info.st_rdev not in nodes,
                     f"device handle remains in PID {proc.name}")
        except (FileNotFoundError, ProcessLookupError):
            continue


def drained(*, stopped=False):
    need(read(CONTROL).get("frozen") is True, "run npu-job admin pause first")
    if not stopped:
        view = read(RUN / "queue.json")
        need(view["frozen"] and not view["jobs"] and 0 <= time.time()-view["at"] <= 8,
             "wait for a fresh paused, empty scheduler snapshot")
    need(not subprocess.check_output([BIN/"squeue", "-a", "-h", "-o", "%i"], timeout=8).strip(),
         "native jobs remain")
    for d in (PRIVATE/"node/active", BASE/"grants"):
        need(d.is_dir() and not any(d.glob("[0-9]*")), f"leases or grants remain: {d}")


def sharing(site):
    states = uda_devices(site["devices"])
    return [i for i, d in states.items() if d["state"] != "shared"]


def report(s):
    problems = []
    actual = {}
    try:
        identities(s["roster"])
        gid = job_gid()
        for p in device_paths(SITE):
            actual[p] = sorted(acl_users(p, gid))
        need(all(ids == sorted(s["applied"].values()) for ids in actual.values()), "ACL drift")
        need(marker() == s["mode"] and not s.get("pending"), "interrupted transfer")
        if s["mode"] == "direct":
            need(s["boot"] == BOOT.read_text().strip() and s["roster"] == s["applied"],
                 "reconfirm direct mode on this boot")
        else:
            need(scheduled(), "invalid scheduling state")
    except (KeyError, OSError, ValueError) as e:
        problems.append(str(e))
    blocked = sharing(SITE)
    if s["require_shared"] and blocked:
        problems.append("driver sharing not confirmed")
    allocation_policy = read(CONTROL).get("require_shared",False) if CONTROL.exists() else None
    return dict(schema=1, allocation_requires_shared=allocation_policy,
                mode=marker(), roster=s["roster"], applied=s["applied"], actual_uids=actual,
                pending=bool(s.get("pending")), require_shared=s["require_shared"],
                sharing_unconfirmed=blocked, maintenance=GATE.exists(), healthy=not problems, problems=problems)


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()[:20]


@contextmanager
def locked():
    with dispatch_lock(), (PRIVATE/"node/allocation.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def execute(args):
    s = read(STATE)
    if (args.action == "access" and not args.mode) or (args.action == "direct" and not args.operation):
        need(not args.dry_run and not getattr(args,"confirm",None) and not getattr(args,"require_shared",False)
             and not getattr(args,"keep_maintenance",None), "specify a mode or operation")
        return report(s)
    manifest = read(REGISTRY / "manifest.json")
    need(manifest["phase"] == "installed" and manifest["version"] == VERSION
         and manifest["profile"]["site"] == read(CONFIG) and not SITE["direct_owners"],
         "complete installation and migrate legacy direct owners first")
    keep = getattr(args, "keep_maintenance", None)
    if keep:
        need(args.mode in ("direct","recover"), "maintenance gate only permits direct entry or recovery")
        args.gate_id = match_gate(Path(keep))
    else:
        need(not GATE.exists(), "separate maintenance gate is active")
    with locked():
        return change(s, args)


def recheck(site, users):
    # No extra npu-smi invocation. Wait for a timer sample started after withdrawal.
    after, until = time.time(), time.monotonic() + 55
    while read(RUN/"hardware.json").get("last", {}).get("smi", 0) < after:
        need(time.monotonic() < until, "no fresh sample after withdrawal, run access recover")
        time.sleep(1)
    idle(site, users, after)


def change(s, args):
    boot = BOOT.read_text().strip()
    switch = args.action == "access"
    recover = switch and args.mode == "recover"
    pending = s.get("pending")
    old = s["applied"]
    roster = s["roster"].copy()
    require_shared = s["require_shared"]
    mode = s["mode"]
    need(s["schema"] == 1 and mode in ("scheduled", "direct"), "invalid access state")
    if switch:
        need(not (args.confirm and args.dry_run), "choose preview or confirmation")
        need(not (recover and args.require_shared), "recovery cannot change the sharing policy")
    if recover:
        need(pending or mode == "direct" or marker() == "blocked", "nothing to recover")
        # A failed grant never becomes a grant on recovery. A withdrawal stays withdrawn.
        if pending:
            roster = {n:u for n,u in roster.items() if pending["roster"].get(n) == u}
        mode = "direct"
    else:
        need(not pending and marker() == mode, "run npu-job admin access recover first")
        if switch:
            mode = args.mode
            require_shared |= args.require_shared
        else:
            need(args.user, "specify a login")
            if args.operation == "grant":
                need(mode == "direct", "enable direct mode first")
                uid = identity(args.user)
                need(roster.get(args.user, uid) == uid, "UID changed")
                roster[args.user] = uid
            else:
                need(args.user in roster, "not on the direct roster")
                del roster[args.user]
            if mode == "direct" and not (args.operation == "revoke" and not old):
                need(s["boot"] == boot and old == s["roster"], "reconfirm direct mode before editing")
        identities(roster)
    cold_edit = not switch and args.operation == "revoke" and not old
    target = roster if not recover and not cold_edit and mode == "direct" else {}
    new = dict(schema=1, mode=mode, roster=roster, applied=target, require_shared=require_shared,
               boot=boot if mode == "direct" and not recover and not cold_edit else None)
    if s["mode"] == "scheduled":
        need(not old, "invalid scheduled state")
    dormant = not switch and mode == "scheduled"
    if not dormant:
        drained()
    allowed = [set(old.values())]
    if pending:
        allowed.append(set(pending["applied"].values()))
    if switch and (recover or s["mode"] == "direct"):
        allowed.append(set())  # udev recreated one or more devices with the cold ACL
    gid = job_gid()
    actual = {p: sorted(acl_users(p, gid)) for p in device_paths(SITE)}
    need(all(set(v) in allowed for v in actual.values()), "unknown device grants, inspect before retrying")
    if require_shared and not recover and (switch or args.operation == "grant"):
        need(not sharing(SITE), "driver sharing is not confirmed for every Device")
    withdrawn = {n:u for n,u in old.items() if target.get(n) != u}
    all_idle = switch and (mode != s["mode"] or recover)
    if all_idle:
        idle(SITE)
    elif withdrawn:
        idle(SITE, withdrawn)
    gate_id = getattr(args, "gate_id", None)
    token = fingerprint([s, new, actual, boot, gate_id])
    result = dict(before=s, after=new, preview=args.dry_run, confirm=token,
                  changed=s != new or any(set(u) != set(target.values()) for u in actual.values()))
    if args.dry_run or not result["changed"]:
        return result
    if switch:
        need(args.confirm == token, "preview the exact change with --dry-run, then pass --confirm TOKEN")
    if dormant:
        store(new)
        return result
    # Preserve the interrupted ACL set until recovery is completely committed.
    if not (recover and pending):
        store(dict(s, pending=new))
    publish(MARK, "blocked\n")
    # Failure at any point leaves admission closed. Recovery only removes known grants.
    drained()
    replace_acls(SITE, allowed, target)
    if (all_idle and not target) or withdrawn:
        recheck(SITE, None if all_idle else withdrawn)
    if not recover:
        identities(roster)
    drained()
    verify_acls(SITE, target)
    need((match_gate(Path(args.keep_maintenance)) == gate_id if gate_id else not GATE.exists())
         and BOOT.read_text().strip() == boot, "maintenance/boot changed")
    if require_shared and not recover and (switch or args.operation == "grant"):
        need(not sharing(SITE), "driver sharing changed during operation")
    store(new)
    publish(MARK, mode + "\n")
    return result


def protected(path):
    need(path.is_absolute() and path.resolve(strict=True) == path, f"invalid protected path: {path}")
    for parent in (path, *path.parents):
        meta = parent.lstat()
        need(meta.st_uid == 0 and not meta.st_mode & 0o022, f"unprotected path: {parent}")
    need(stat.S_ISREG(path.lstat().st_mode) and path.stat().st_nlink == 1, f"expected regular file: {path}")


def match_gate(reference):
    protected(reference)
    protected(GATE)
    meta = GATE.stat()
    data = GATE.read_bytes()
    need(not reference.samefile(GATE) and data == reference.read_bytes() and
         0 < len(data) < 4096 and data.strip() and data.strip() not in (b"reset trial", b"reset closed")
         and not data.startswith(b"package removal ") and
         (meta.st_mode & 0o004 or (meta.st_mode & 0o040 and meta.st_gid == grp.getgrnam("slurm").gr_gid)),
         "unrecognized or unreadable maintenance gate")
    return fingerprint([data.hex(), meta.st_gid, meta.st_mode, meta.st_ino, meta.st_dev])
