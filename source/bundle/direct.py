"""Transactional changes to a standalone host's explicitly managed CANN baseline."""
import base64
import copy
import json
import os
from pathlib import Path
import pwd
import re
import secrets
import stat
import runpy

import backend
from layout import BASE, profile, device_paths

SITE = "/etc/npu-job/site.json"


def access(names, job=True):
    entries = ["user::rw-"] + ["user:" + user + ":rw-" for user in names] + ["group::---"]
    if job:
        entries.append("group:npu-job-device:rw-")
    if names or job:
        entries.append("mask::rw-")
    return "\n".join(entries + ["other::---"])


def rule(site):
    root = Path(__file__).resolve().parent
    if not (root/"host").exists():
        root = root.parents[1]
    return runpy.run_path(str(root/"host/devices/render-rule.py"))["render"](site)


def check_idle(site, users):
    """Do not revoke an account while it retains open device handles."""
    ids = {pwd.getpwnam(n).pw_uid for n in users}
    if not ids:
        return
    nodes = {os.stat(path).st_rdev for path in device_paths(site)}
    for proc in Path("/proc").glob("[0-9]*"):
        try:
            line = next(s for s in (proc/"status").read_text().splitlines() if s.startswith("Uid:"))
            if not ids.intersection(map(int, line.split()[1:])):
                continue
            for fd in (proc/"fd").iterdir():
                try:
                    info = fd.stat()
                except FileNotFoundError:
                    continue
                if stat.S_ISCHR(info.st_mode) and info.st_rdev in nodes:
                    raise ValueError(f"device handle still in use by PID {proc.name}")
        except (FileNotFoundError, ProcessLookupError):
            continue


def check_acl(text, expected, path):
    if sorted(text.splitlines()) != sorted(expected.splitlines()):
        raise ValueError(f"unexpected device ACL: {path}")


def configure(manager, manifest, args, atomic, signature, read):
    if not manifest or manifest["profile"]["role"] != "standalone":
        raise ValueError("install the standalone role first")
    m = manifest
    site = profile(m["profile"])
    old = site["direct_owners"]
    active = m["phase"] == "configuring-direct"
    if args.recover != active or (not active and m["phase"] != "installed"):
        raise ValueError("use --recover only for an interrupted direct update")
    if active:
        plan = m["direct_change"]
        new = plan["direct"]
    else:
        if bool(args.grant) == bool(args.revoke) or not args.inventory_file or not args.rule:
            raise ValueError("supply --profile, --rule and one of --grant USER / --revoke USER")
        user = args.grant or args.revoke
        if user not in site["owners"]:
            raise ValueError("only a registered site owner may be selected")
        new = [u for u in site["owners"] if u == args.grant or (u in old and u != args.revoke)]
        plan = dict(rule=args.rule, direct=new, token="direct-" + secrets.token_hex(12), files={})
        if not re.fullmatch(r"/etc/udev/rules.d/[a-zA-Z0-9._-]+[.]rules", args.rule):
            raise ValueError("use the absolute path of the host baseline rule")
        if (not Path(args.inventory_file).is_absolute() or args.inventory_file.startswith("//")
                or str(Path(args.inventory_file)) != args.inventory_file):
            raise ValueError("use an absolute profile filename")
        if read(manager.path(args.inventory_file)) != m["profile"] or read(manager.path(SITE)) != m["profile"]["site"]:
            raise ValueError("deployment profile, installed site and receipt must agree")
        if manager.path(args.rule).read_bytes() != rule(site):
            raise ValueError("use the baseline emitted by host/devices/render-rule.py")
        if not args.rule.rsplit("/", 1)[1] < "99-zzz-npu-job-device.rules":
            raise ValueError("the baseline must run before the job group rule")
        for path in (args.inventory_file, args.rule, SITE):
            dest = manager.path(path)
            sig = signature(dest)
            if (not sig or "sha" not in sig or sig["mode"] & 0o022 or
                    (manager.live and (sig["uid"] or dest.resolve() != dest))):
                raise ValueError("expected protected regular file: " + path)
            if manager.live and any(p.stat().st_uid or p.stat().st_mode & 0o022 for p in dest.parents):
                raise ValueError("unprotected parent of " + path)
            plan["files"][path] = [sig, base64.b64encode(dest.read_bytes()).decode()]
        if manager.live:
            plan["identities"] = {n: pwd.getpwnam(n).pw_uid for n in set(old + new)}
            if any(uid < 1000 for uid in plan["identities"].values()) or len(set(plan["identities"].values())) != len(plan["identities"]):
                raise ValueError("invalid developer identity")
            info = m["backend"]
            for field in ("installed_acls", "acls"):
                if set(info[field]) != set(device_paths(site)):
                    raise ValueError("device list differs from receipt")
                for path, text in info[field].items():
                    check_acl(text, access(old, field == "installed_acls"), path)
            manager.verify(m)
            for path, saved in info["installed_acls"].items():
                check_acl(backend.acl(path), saved, path)
                if pwd.getpwuid(os.lstat(path).st_uid).pw_name not in ("root", "HwHiAiUser"):
                    raise ValueError("direct access requires driver-owned devices")
            check_idle(site, set(old) - set(new))
        else:
            manager.verify(m)
    result = dict(before=new if active else old, after=old if active else new,
                  changed=set(new) != set(old), preview=args.dry_run, recovery=active)
    if args.dry_run or not result["changed"]:
        return result
    candidate = copy.deepcopy(m["profile"])
    candidate["site"]["direct_owners"] = new
    target = profile(candidate)
    def encoded(obj):
        return (json.dumps(obj, ensure_ascii=False, indent=2) + "\n").encode()
    gate = manager.path(BASE + "/admission/maintenance")
    token = "package removal " + plan["token"] + "\n"

    def apply(restore):
        names = old if restore else new
        if manager.live and any(pwd.getpwnam(n).pw_uid != uid for n, uid in plan["identities"].items()):
            raise ValueError("owner UID changed during the operation")
        record = copy.deepcopy(m)
        for path, (sig, content) in plan["files"].items():
            dest = manager.path(path)
            proposed = (rule(target) if path == plan["rule"] else
                        encoded(candidate["site"] if path == SITE else candidate))
            prior = base64.b64decode(content)
            current = signature(dest)
            if (not current or any(current.get(k) != sig[k] for k in ("uid","gid","mode"))
                    or dest.read_bytes() not in (prior, proposed)):
                raise ValueError("file changed independently: " + path)
            want = prior if restore else proposed
            if dest.read_bytes() != want:
                atomic(dest, want, sig["mode"], sig["uid"], sig["gid"])
        record["profile"] = m["profile"] if restore else candidate
        record["files"][SITE] = signature(manager.path(SITE))
        if manager.live:
            backend.run("udevadm", "control", "--reload-rules")
            backend.run("udevadm", "settle", "--timeout=15")
            info = record["backend"]
            for path in device_paths(site):
                node = os.lstat(path)
                if not stat.S_ISCHR(node.st_mode) or pwd.getpwuid(node.st_uid).pw_name not in ("root", "HwHiAiUser"):
                    raise ValueError("device type or owner changed: " + path)
                current = backend.acl(path)
                if set(current.splitlines()) not in [set(access(group).splitlines()) for group in (old, new)]:
                    raise ValueError("concurrent ACL change: " + path)
                want = access(names)
                if set(current.splitlines()) != set(want.splitlines()):
                    backend.run("setfacl", "--set-file=-", path, stdin=want + "\n")
                actual = backend.acl(path)
                check_acl(actual, want, path)
                info["installed_acls"][path] = actual
                info["acls"][path] = access(sorted(names, key=lambda n: pwd.getpwnam(n).pw_uid), False)
            if not restore:
                check_idle(site, set(old) - set(new))
        manager.verify(record)
        record["phase"] = "installed"
        record.pop("direct_change", None)
        if manager.live and gate.exists() and gate.read_text() == token:
            gate.unlink()
        manager.save(record)

    if active:
        if manager.live:
            backend.fence(plan["token"])
        apply(True)
    else:
        m["direct_change"] = plan
        m["phase"] = "configuring-direct"
        manager.save(m)
        if manager.live:
            try:
                backend.fence(plan["token"])
            except BaseException:
                m["phase"] = "installed"
                m.pop("direct_change")
                manager.save(m)
                raise
        try:
            if manager.live:
                check_idle(site, set(old) - set(new))
            apply(False)
        except BaseException:
            apply(True)
            raise
    return result
