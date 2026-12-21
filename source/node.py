#!/usr/bin/python3 -EsB
"""Compute-node lease, local time limit and verified GRES release."""
import fcntl
import json
import math
import os
from pathlib import Path
import pwd
import re
import signal
import subprocess
import sys
import time

from adapters.cann import parse_devices
from settings import SITE, current_epoch
from unified import membership, scope, task_job, tasks
from common import BASE, POLICY_VERSION, publish

NODE = BASE / "private/node"
HEARTBEAT=Path("/run/npu-job-watchdog.heartbeat")

def check_epoch(item):
    if item.get("epoch", "initial") != current_epoch():
        raise RuntimeError("allocation belongs to a different scheduler epoch")
    return item


def boot():
    return Path("/proc/sys/kernel/random/boot_id").read_text().strip()


def write(path, data):
    publish(path,json.dumps(data),0o600)


def stamp(native, generation):
    return f"{int(native)}-{int(generation)}"


def plan(native, generation, uid, mask, budget, attempt=0):
    key=stamp(native,generation)
    write(NODE/"plans"/key,dict(epoch=current_epoch(),job=native,gen=generation,uid=uid,mask=mask,policy_version=POLICY_VERSION,
                                 attempt=attempt,budget=-1 if math.isinf(budget) else budget))


def withdraw_plan(native, generation, grant_path, attempt=None):
    """Caller has held and re-read the native PENDING job. Serialize with Prolog."""
    key = stamp(native, generation)
    with (NODE/"allocation.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if any((NODE/directory/key).exists() for directory in ("active", "released")):
            return False
        path = NODE/"plans"/key
        if path.exists():
            saved = json.loads(path.read_text())
            if attempt is not None and saved.get("attempt",0)!=attempt and not (
                    saved.get("withdrawn") and saved.get("attempt",0)<attempt):
                return False
            saved["withdrawn"] = True
            write(path,saved)
        grant_path.unlink(missing_ok=True)
        return True


def save_deadline(native, generation, deadline, **receipt):
    path=NODE/"stops"/stamp(native,generation)
    if path.exists():
        deadline=min(deadline,check_epoch(json.loads(path.read_text()))["at"])
    write(path,dict(epoch=current_epoch(),at=deadline,**receipt))

def withdraw_deadline(native, generation):
    key = stamp(native, generation)
    with (NODE/"allocation.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if (NODE/"stops"/(key+".observed")).exists() or (NODE/"released"/key).exists():
            return False
        (NODE/"stops"/key).unlink(missing_ok=True)
        return True


def active():
    items=[]
    for path in (NODE/"active").glob("[0-9]*"):
        try:
            items.append(check_epoch(json.loads(path.read_text())))
        except FileNotFoundError:
            continue
    return items


def local_start(native, gen, uid, started, sluid):
    key=stamp(native,gen)
    with (NODE/"allocation.lock").open("a") as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        path=NODE/"active"/key
        if path.exists():
            existing=check_epoch(json.loads(path.read_text()))
            if (existing.get("native_start"),existing.get("sluid"))==(started,sluid):
                return
            raise RuntimeError("unexpected duplicate generation")
        item=json.loads((NODE/"plans"/key).read_text())
        check_epoch(item)
        if item.get("withdrawn") or item["uid"]!=uid or not 1<=item["mask"]< (1<<SITE["devices"]):
            raise RuntimeError("invalid dispatch identity")
        fields=(BASE/"grants"/str(native)).read_text().split()
        attempt = int(fields[4]) if len(fields) >= 5 else 0
        if [int(fields[0]),int(fields[1]),int(fields[2],16),attempt]!=[uid,gen,item["mask"],item.get("attempt",0)]:
            raise RuntimeError("grant and node plan disagree")
        if (NODE/"released"/key).exists() or any(j["mask"]&item["mask"] for j in active()):
            raise RuntimeError("previous Device release unverified")
        if time.time()-HEARTBEAT.stat().st_mtime>4:
            raise RuntimeError("compute watchdog unavailable")
        accepted=time.time()
        item.update(start=accepted,native_start=started,sluid=sluid,prolog_at=accepted,boot=boot(),anchor=time.monotonic())
        write(path,item)


def process_uids(pid):
    # procfs directory ownership can differ from task credentials for a non-dumpable process.
    with open(f"/proc/{pid}/status") as status:
        for line in status:
            if line.startswith("Uid:"):
                return tuple(map(int,line.split()[1:3]))
    raise ProcessLookupError(pid)


def task_pids(item):
    return tasks(SITE, item["job"])


def terminate(item):
    for pid in task_pids(item):
        try:
            fd=os.pidfd_open(pid)
        except ProcessLookupError:
            continue
        try:
            if task_job(membership(pid), SITE) == item["job"] and process_uids(pid)!=(0,0):
                signal.pidfd_send_signal(fd,signal.SIGKILL)
        except (FileNotFoundError,ProcessLookupError):
            pass
        finally:
            os.close(fd)


def driver_clear(item, parser):
    # The caller runs only at job release. Verify target IDs even for jobs without a GPU context.
    raw=subprocess.check_output([SITE["npu_smi"],"info"],text=True,timeout=8)
    devices,rows=parser(raw)
    if set(devices)!=set(range(SITE["devices"])):
        raise ValueError("driver inventory incomplete")
    owners={pwd.getpwnam(name).pw_uid for name in SITE["direct_owners"]}
    for pid,device in rows:
        if not (item["mask"] & (1<<device)):
            continue
        try:
            stat=Path(f"/proc/{pid}/stat")
            ident=stat.read_text().rsplit(")",1)[1].split()
            uid=process_uids(pid)[1]
            group=membership(pid)
            # Direct-owner contexts can legitimately share the allocated hardware.
            if (uid in owners and not group.startswith(scope(SITE) + "/") and not int(ident[6])&4
                    and stat.read_text().rsplit(")",1)[1].split()[19]==ident[19]):
                continue
        except (FileNotFoundError, ProcessLookupError):
            pass
        return False
    return True


def release_record(native,uid,gen,sluid,started,manual):
    # Termination RPCs carry the SLUID of the retiring allocation. Its credential
    # may be absent or already reflect a requeue. A JobID alone is never sufficient.
    found={}
    for directory in ("active","released"):
        base=NODE/directory
        candidates=([base/stamp(native,gen)] if manual else base.glob(f"{native}-*"))
        for path in candidates:
            if not path.exists():
                continue
            r=json.loads(path.read_text())
            check_epoch(r)
            if (r["job"],r["uid"])!=(native,uid):
                continue
            if manual:
                match=r["gen"]==gen
            elif sluid:
                match=r.get("sluid")==sluid
            else:
                match=(started is not None and r.get("native_start")==started and
                       (gen is None or r["gen"]==gen))
            if match:
                found[r["gen"]]=(directory,r)
    if len(found)!=1:
        raise RuntimeError(f"unmatched allocation job={native} uid={uid} restart={gen} start={started} sluid={sluid}")
    return next(iter(found.values()))


def finish(native,uid,gen,sluid=None,started=None,manual=False):
    with (NODE/"allocation.lock").open("a") as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        directory,item=release_record(native,uid,gen,sluid,started,manual)
    if directory=="released":
        return
    key=stamp(native,item["gen"])
    limit=time.monotonic()+70
    while time.monotonic()<limit:
        users=[]
        if (NODE/"released"/key).exists():
            return
        for pid in task_pids(item):
            try:
                if process_uids(pid)!=(0,0):
                    users.append(pid)
            except (FileNotFoundError,ProcessLookupError):
                continue
        if not users and driver_clear(item,parse_devices):
            with (NODE/"allocation.lock").open("a") as lock:
                fcntl.flock(lock,fcntl.LOCK_EX)
                if (NODE/"released"/key).exists():
                    (NODE/"active"/key).unlink(missing_ok=True)
                    return
                check_epoch(item)
                if json.loads((NODE/"active"/key).read_text()) != item:
                    raise RuntimeError("allocation changed before release")
                item["end"]=time.time()
                write(NODE/"released"/key,item)
                (NODE/"active"/key).unlink(missing_ok=True)
            return
        time.sleep(0.5)
    raise RuntimeError("driver/cgroup release unverified; allocation remains blocked")


def watch():
    current_boot=boot()
    publish(HEARTBEAT,POLICY_VERSION+"\n")
    while True:
        now=time.time()
        for item in active():
            if item["boot"] != current_boot:
                continue   # retained for explicit boot reconciliation
            key=stamp(item["job"],item["gen"])
            stop=NODE/"stops"/key
            hard=(item["budget"]>=0 and time.monotonic()-item["anchor"]>=item["budget"])
            try:
                saving=now>=check_epoch(json.loads(stop.read_text()))["at"]
            except FileNotFoundError:
                saving=False
            if hard or saving:
                with (NODE/"allocation.lock").open("a") as lock:
                    fcntl.flock(lock,fcntl.LOCK_EX)
                    if not hard and (not stop.exists() or now < check_epoch(json.loads(stop.read_text()))["at"]):
                        continue
                    if (NODE/"active"/key).exists() and not (NODE/"released"/key).exists():
                        expired=NODE/"stops"/(key+".observed")
                        if not expired.exists():
                            write(expired,dict(at=now,reason="hard" if hard else "saving",key=key))
                        terminate(item)
        HEARTBEAT.touch()
        time.sleep(.25)


if __name__=="__main__":
    if len(sys.argv)>1 and sys.argv[1]=="watch":
        watch()
    elif len(sys.argv)==5 and sys.argv[1]=="verify":
        finish(*map(int,sys.argv[2:]),manual=True)
    else:
        env=os.environ
        native,uid=int(env["SLURM_JOB_ID"]),int(env["SLURM_JOB_UID"])
        gen=int(env["SLURM_JOB_RESTART_COUNT"]) if "SLURM_JOB_RESTART_COUNT" in env else None
        sluid=env.get("SLURM_JOB_SLUID")
        if sluid is not None and not re.fullmatch(r"[a-zA-Z0-9]{1,14}",sluid):
            raise RuntimeError("invalid native allocation identifier")
        started=int(env["SLURM_JOB_START_TIME"]) if "SLURM_JOB_START_TIME" in env else None
        if env["SLURM_SCRIPT_CONTEXT"]=="prolog_slurmd":
            if started is None:
                raise RuntimeError("native allocation has no start time")
            local_start(native,gen or 0,uid,started,sluid)
        elif env["SLURM_SCRIPT_CONTEXT"]=="epilog_slurmd":
            finish(native,uid,gen,sluid,started)
        else:
            raise RuntimeError("unknown Slurm hook")
