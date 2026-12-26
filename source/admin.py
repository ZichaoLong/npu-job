#!/usr/bin/python3 -EsB
"""Root-only, per-account administration of the NPU job scheduler."""
import contextlib
import fcntl
import json
import os
from pathlib import Path
import pwd
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import time

from arguments import build_parser, commands
from settings import SITE, current_epoch
from common import BASE,BIN,RUN,dispatch_lock,publish
from service import authorized,cmd,entitled,rows,TERMINAL
from policy import MAX_AGING,MAX_JOBS,MAX_RUNNING,ids
import node
import reporting
import access
from policy import QOS

OWNERS=set(SITE["owners"])
PRIVATE=BASE/"private"
CONTROL=PRIVATE/"control.json"
OPEN=Path("/var/lib/npu-job-scheduler/public")


def request(action,key):
    with socket.socket(socket.AF_UNIX,socket.SOCK_SEQPACKET) as s:
        s.settimeout(8)
        s.connect(str(RUN/"control.sock"))
        s.sendall(f"{action} {key}".encode())
        answer=s.recv(512).decode()
        if answer!="OK":
            raise ValueError(answer)

def fence_unstarted(uid, tier, elevated):
    """Linearize withdrawal with node acceptance before publishing the new grant."""
    for key, row in rows(cmd("scontrol","--json","show","jobs")).items():
        if row["UserId"] != uid:
            continue
        native_tier={"primary-wait":1,"primary-preempt":1,"priority":2,"standard":3}.get(row.get("QOS"))
        if native_tier is None or entitled(tier,elevated,native_tier):
            continue
        native=int(row["JobId"])
        grant=BASE/"grants"/str(native)
        if not grant.exists():
            continue
        generation=int(row.get("Restarts",0))
        ident=node.stamp(native,generation)
        until=time.monotonic()+95
        while True:
            if any((node.NODE/k/ident).exists() for k in ("active","released")):
                break
            latest=rows(cmd("scontrol","--json","show","jobs")).get(key,{})
            state=latest.get("JobState","MISSING")
            if state in TERMINAL or state=="MISSING" or int(latest.get("Restarts",0))!=generation:
                break
            if state=="PENDING":
                if latest.get("Priority")==0:
                    node.withdraw_plan(native, generation, grant)
                    break
                try:
                    cmd("scontrol","hold",key)
                except RuntimeError:
                    # The controller may already have dispatched this generation.
                    if rows(cmd("scontrol","--json","show","jobs")).get(key,{}).get("JobState")=="PENDING":
                        raise
            if time.monotonic()>=until:
                raise RuntimeError(f"Job {key} 的节点分配尚未确认，请核对后重试撤权")
            time.sleep(.1)


def save_account(user,tier,elevated,opened):
    uid=pwd.getpwnam(user).pw_uid
    if uid<1000 or (tier==1) != (user in OWNERS):
        raise ValueError("use a developer account; permanent tier 1 follows owners in /etc/npu-job/site.json")
    qos=["standard"]
    if tier<=2 or elevated:
        qos.append("priority")
    if tier==1 or elevated:
        qos.extend(("primary-wait","primary-preempt"))
    assoc=["where","cluster="+SITE["cluster"],"account=shared","user="+user]
    if not cmd("sacctmgr","-nP","list","association",*assoc,"format=User").strip():
        cmd("sacctmgr","-i","add","user",user,"cluster="+SITE["cluster"],"account=shared")
    # Change the site gate first on revocation, and last on privilege expansion.
    path=BASE/"admission"/f"user-{uid}"
    def publish_gate():
        publish(path,f"{tier} {int(elevated)} {int(opened)}\n",0o644)
    old=authorized(uid)
    if (old[1] and not elevated) or (old[2] and not opened) or old[0] and tier>old[0]:
        with dispatch_lock():
            if (old[1] and not elevated) or (old[0] and tier>old[0]):
                fence_unstarted(uid,tier,elevated)
            publish_gate()
    cmd("sacctmgr","-i","modify","user",*assoc,"set","QOS="+",".join(qos),
        "DefaultQOS="+qos[0],f"MaxJobs={MAX_RUNNING}",f"MaxSubmitJobs={MAX_JOBS}",f"MaxJobsAccrue={MAX_AGING}")
    with dispatch_lock():
        publish_gate()
    OPEN.mkdir(exist_ok=True,mode=0o755)
    marker=OPEN/f"open-{uid}"
    if opened:
        publish(marker,"1\n")
    else:
        marker.unlink(missing_ok=True)
    return dict(user=user,uid=uid,tier=tier,elevated=elevated,opened=opened)


def native_controller_active():
    for comm in Path("/proc").glob("[0-9]*/comm"):
        try:
            if comm.read_text().strip()=="slurmctld" and (comm.parent/"exe").exists() and os.readlink(comm.parent/"ns/pid")==os.readlink("/proc/self/ns/pid"):
                return True
        except (FileNotFoundError,ProcessLookupError):
            continue
    return False


def cold_backup(folder, keep=None, portable=False):
    gate=BASE/"admission/maintenance"
    text="closed for cold snapshot\n"
    if keep:
        gate_id=access.match_gate(Path(keep))
        access.drained()
    else:
        if gate.exists(): raise ValueError("maintenance is already in progress")
        import recovery
        recovery.install_gate(text)
        our_gate=gate.stat()
    resume=False
    try:
        # All new RPCs now see the gate. A cold backup does not cancel jobs.
        if cmd("squeue","-a","-h","-o","%i").strip() or list((PRIVATE/"node/active").glob("[0-9]*")):
            raise ValueError("drain all pending and running jobs before a cold snapshot")
        view=json.loads((RUN/"queue.json").read_text())
        if (view["jobs"] or not view["frozen"] or not 0 <= time.time()-view["at"] <= 8
                or view.get("epoch") != current_epoch() or any((BASE/"grants").glob("[0-9]*"))
                or any((BASE/"admission/tickets").iterdir())):
            raise ValueError("pause the drained scheduler before a cold snapshot")
        if not re.search(r"DBD Agent queue size:\s+0\b",cmd("sdiag")):
            raise ValueError("pending accounting messages")
        if native_controller_active():
            subprocess.run(["systemctl","stop","slurmctld"],check=True)
            resume=True
        if native_controller_active():
            raise ValueError("controller state did not reach cold storage")
        import reset
        reset.schema(reset.DB)
        return backup(folder, cold=True, portable=portable)
    finally:
        if resume:
            subprocess.run(["systemctl","start","slurmctld"],check=True)
        if keep:
            if access.match_gate(Path(keep))!=gate_id:
                raise ValueError("maintenance gate changed during cold backup")
        elif gate.read_text()==text and os.path.samestat(our_gate,gate.stat()):
            gate.unlink()
        else:
            raise ValueError("unexpected maintenance gate after cold backup")

def backup(folder, cold=False, portable=False):
    folder=Path(folder).absolute()
    folder.mkdir(mode=0o700)
    try:
        with contextlib.closing(sqlite3.connect((PRIVATE/"jobs.sqlite").as_uri()+"?mode=ro",uri=True)) as db, contextlib.closing(sqlite3.connect(folder/"jobs.sqlite")) as copy:
            db.backup(copy)
        with (folder/"accounting.sql").open("xb") as out:
            subprocess.run(["/usr/bin/mariadb-dump","--single-transaction","--databases",SITE["cluster"]+"_slurm_acct"],stdout=out,check=True)
        for src,name in ((BASE/"admission","admission"),(Path("/etc/slurm"),"slurm-conf"),
                         (BASE/"private/node","node"),(Path("/var/lib/slurm/ctld"),"slurm-ctld")):
            subprocess.run(["cp","-a",str(src),str(folder/name)],check=True)
            if name=="admission":
                shutil.rmtree(folder/name/"tickets",ignore_errors=True)
                (folder/name/"maintenance").unlink(missing_ok=True)
            if name=="node":
                for transient in ("healthy","allocation.lock"):
                    (folder/name/transient).unlink(missing_ok=True)
        if CONTROL.exists():
            shutil.copy2(CONTROL,folder/"control.json")
        view=json.loads((RUN/"queue.json").read_text()) if (RUN/"queue.json").exists() else {}
        metadata=dict(at=time.time(),epoch=current_epoch(),cold=cold,portable=portable,jobs=[j["key"] for j in view.get("jobs",[])],
                      active=[f.name for f in (PRIVATE/"node/active").glob("[0-9]*")],
                      version=cmd("scontrol","--version").strip())
        if cold:
            import reset, recovery
            metadata["accounting"]=reset.accounting_count()
            metadata["job_tables"]=recovery.native_history()
            if native_controller_active() or metadata["jobs"] or metadata["active"]:
                raise ValueError("cold backup lost quiescence")
        publish(folder/"manifest.json",json.dumps(metadata),0o600)
        # A migration copy made by the new binary for the old backend has no access state.
        if cold and access.scheduled():
            import recovery
            seal=recovery.record(folder)
            metadata["snapshot_sha256"]=seal
            if portable:
                metadata["replacement_sha256"]=seal
        elif portable:
            raise ValueError("access mode changed")
        return metadata
    except BaseException:
        print("Incomplete snapshot:",folder,file=sys.stderr)
        raise


def restore(folder, replacement=None, apply=False, target_epoch=None, snapshot=None):
    folder=Path(folder).resolve(strict=True)
    if folder.stat().st_uid or folder.stat().st_mode & 0o077:
        raise ValueError("restore requires a root-owned private snapshot")
    m=json.loads((folder/"manifest.json").read_text())
    if os.path.lexists(access.GATE):
        raise ValueError("independent maintenance gate present, leave it in place")
    if (folder/"admission/access").read_text()!="scheduled\n" or (folder/"admission/maintenance").exists():
        raise ValueError("restore requires a scheduled snapshot without a maintenance gate")
    access.verify_acls(SITE, {})
    if not replacement and m.get("epoch","initial") != current_epoch():
        raise ValueError("cold backup belongs to a different scheduler epoch")
    if not m.get("cold"):
        raise ValueError("full restore requires a cold snapshot of the controller spool")
    if m["jobs"] or m["active"] or list((PRIVATE/"node/active").glob("[0-9]*")):
        raise ValueError("restore only a drained snapshot onto a drained node")
    for proc in Path("/proc").glob("[0-9]*/comm"):
        try:
            if os.readlink(proc.parent/"ns/pid")!=os.readlink("/proc/self/ns/pid"):continue
            if proc.read_text().strip() in ("slurmd","slurmctld","slurmdbd") and (proc.parent/"exe").exists():
                raise ValueError("stop the Slurm daemons before offline restore")
            argv=(proc.parent/"cmdline").read_bytes().split(bytes([0]))
            if (b"/usr/local/lib/npu-job-scheduler/service.py" in argv or
                  (b"/usr/local/lib/npu-job-scheduler/node.py" in argv and b"watch" in argv)):
                raise ValueError("stop the site service and watchdog before offline restore")
        except (FileNotFoundError,ProcessLookupError):
            continue
    for unit in ("npu-job-scheduler","slurmd","slurmctld","slurmdbd","npu-job-watchdog"):
        if Path("/run/systemd/system").is_dir() and subprocess.run(["systemctl","is-active","--quiet",unit]).returncode==0:
            raise ValueError("stop "+unit+" before offline restore")
    if replacement:
        import recovery
        plan = recovery.prepare(folder,replacement,cmd("scontrol","--version").strip())
        if not apply:
            return dict(replace=False,verified=True,epoch=plan['epoch'],target_epoch=plan["target_epoch"],
                        requires="--source-offline --target-epoch TARGET --apply")
        if target_epoch != plan["target_epoch"]:
            raise ValueError("specify the exact --target-epoch reported by preview")
        recovery.begin(replacement)
    else:
        import recovery
        plan=recovery.same_epoch(folder,snapshot,cmd("scontrol","--version").strip())
        if not apply:
            return dict(replace=False,verified=True,target_epoch=plan["epoch"],snapshot=plan["snapshot"],
                        retained_observations=plan["observations"],
                        requires="--snapshot SHA256 --target-epoch EPOCH --apply")
        if not snapshot or target_epoch != plan["epoch"]:
            raise ValueError("confirm --snapshot and --target-epoch from preview")
        recovery.begin(snapshot)
    # Configuration and controller spool may contain Slurm-owned files.
    for name,dst in (("admission",BASE/"admission"),("slurm-conf",Path("/etc/slurm")),("node",PRIVATE/"node"),("slurm-ctld",Path("/var/lib/slurm/ctld"))):
        if name in ("slurm-conf","node"):
            # Keep verified target config and fresh node state, never replay old grants.
            continue
        if name=="admission":
            if not replacement:
                continue
            # Keep the new gate in place, even on a failed or interrupted copy.
            for f in (folder/name).glob("user-*"):
                publish(dst/f.name,f.read_text())
            continue
        saved=dst.with_name(dst.name+".before-restore-"+str(time.time_ns()))
        os.rename(dst,saved)
        subprocess.run(["cp","-a",str(folder/name),str(dst)],check=True)
    with (folder/"accounting.sql").open("rb") as sql:
        subprocess.run(["/usr/bin/mariadb"],stdin=sql,check=True)
    observations=None if replacement else plan["observations"]
    if not observations:
        for ext in ("-wal","-shm"):
            (PRIVATE/("jobs.sqlite"+ext)).unlink(missing_ok=True)
        shutil.copy2(folder/"jobs.sqlite",PRIVATE/"jobs.sqlite")
    # Same-epoch recovery must not undo newer device drains or sharing policy.
    if replacement:
        cfg=recovery.target_control(folder)
        publish(CONTROL,json.dumps(cfg),0o600)
    for f in (BASE/"grants").glob("[0-9]*"):
        f.unlink()
    OPEN.mkdir(exist_ok=True)
    for marker in OPEN.glob("open-*"):
        marker.unlink()
    for path in (BASE/"admission").glob("user-*"):
        if path.read_text().split()[2]=="1":
            publish(OPEN/("open-"+path.name[5:]),"1\n")
    recovery.verify_import(folder, m, replacement or snapshot, observations)
    if replacement:
        recovery.finish(plan)
        return dict(restored=str(folder),epoch=plan["epoch"],frozen=True,maintenance=str(access.GATE))
    recovery.clear_pending()
    return dict(restored=str(folder),frozen=True,maintenance=str(access.GATE),epoch=plan["epoch"],
                retained_observations=observations)


def audit_sample():
    view=json.loads((RUN/"queue.json").read_text())
    leases={(r["job"],r["gen"]):r for r in node.active()}
    native=rows(cmd("scontrol","--json","show","jobs"))
    active_native={k:r for k,r in native.items() if r["JobState"] not in TERMINAL}
    differences,transitions=[],[]
    held,starting=0,0
    keys={j["key"] for j in view["jobs"]}
    for key in sorted(active_native.keys()-keys):
        differences.append([key,"native job missing from site"])
    for j in view["jobs"]:
        key,mask,state=j["key"],j["mask"],j["state"]
        row=native.get(key)
        ident,gen=j["native"],j["restarts"]
        lease=leases.pop((ident,gen),None) if mask else None
        filename=node.stamp(ident,gen)
        if mask & (held|starting):
            differences.append([key,"overlapping assignment"])
        if state=="starting":
            starting |= mask
        else:
            held |= mask
        if lease and (lease["uid"],lease["mask"],lease.get("attempt",0))!=(j["uid"],mask,j["attempt"]):
            differences.append([key,"node UID, mask or attempt disagrees"])
        if not row:
            differences.append([key,"site job missing from native controller"])
            continue
        if row["UserId"]!=j["uid"]:
            differences.append([key,"native UID disagrees"])
        native_state=row["JobState"]
        previous=j.get("awaiting_generation",-1)
        if previous>=0 and (native_state in TERMINAL or row["Restarts"] in (previous,previous+1)):
            transitions.append([key,"awaiting native requeue confirmation"])
            continue
        if mask and (row["JobId"]!=ident or row["Restarts"]!=gen):
            differences.append([key,"native allocation identity disagrees"])
        if not mask and row["Restarts"]!=gen:
            differences.append([key,"native generation disagrees"])
        if native_state in TERMINAL:
            differences.append([key,"site job remains after native completion"])
        if state in ("pending","restore") and native_state!="PENDING":
            differences.append([key,"site waiting while native state is "+native_state])
        if mask:
            typed=re.findall(r"(?:^|,)(?:gres/)?npu:id(\d+):1(?=,|$)",row.get("Gres",""))
            if typed and sum(1<<int(i) for i in typed)!=mask:
                differences.append([key,"native requested devices disagree"])
        if state=="starting":
            plan=node.NODE/"plans"/filename
            try:
                data=json.loads(plan.read_text())
            except FileNotFoundError:
                data={}
            if (data.get("uid"),data.get("mask"),data.get("attempt",0))!=(j["uid"],mask,j["attempt"]) or data.get("withdrawn"):
                differences.append([key,"start plan missing, withdrawn or inconsistent"])
            if lease:
                transitions.append([key,"node accepted, awaiting publication"])
        elif mask:
            if not lease:
                differences.append([key,"active site allocation missing from node"])
            if native_state not in ("RUNNING","COMPLETING","SIGNALING","STOPPED"):
                differences.append([key,"active site allocation while native state is "+native_state])
    for lease in leases.values():
        differences.append([str(lease["job"]),"unmatched node lease",lease["gen"],ids(lease["mask"])])
    return dict(snapshot_at=view["at"],assigned=ids(held),starting=ids(starting),frozen=view["frozen"],
                drained=view["offline"],native_jobs=len(active_native),site_jobs=len(keys),
                differences=differences,transitions=transitions)


def audit():
    first=audit_sample()
    until=time.monotonic()+4
    while time.monotonic()<until:
        time.sleep(.2)
        if json.loads((RUN/"queue.json").read_text())["at"]>first["snapshot_at"]:
            break
    second=audit_sample()
    now=time.time()
    fresh=(now-first["snapshot_at"]<=8 and now-second["snapshot_at"]<=8
           and second["snapshot_at"]>first["snapshot_at"])
    before,after=first["differences"],second["differences"]
    persistent=[d for d in after if fresh and d in before]
    transient=[d for d in before+after if d not in persistent]
    second.update(at=now,snapshot_age=round(now-second["snapshot_at"],2),fresh=fresh,
                  first_snapshot_at=first["snapshot_at"],differences=persistent,
                  transient=[v for i,v in enumerate(transient) if v not in transient[:i]],
                  status="stale" if not fresh else "differences" if persistent else "transition" if transient or second["transitions"] else "ok")
    return second


def device_health(config):
    """Report separate observations. None of these proves an application can initialize."""
    from status_data import read_status
    view = read_status(local=True)
    q = view["queue"]
    hw = view["hardware"] or {}
    samples = {} if view["hardware_stale"] else {d["id"]: d for d in hw["devices"]}
    leases = node.active()
    result = []
    for i, current in node.uda_devices(SITE["devices"]).items():
        bit = 1 << i
        jobs = [j["key"] for j in q["jobs"] if j["mask"] & bit]
        active = [dict(job=r["job"], generation=r["gen"], attempt=r.get("attempt", 0),
                       release_blocker=node.release_status(r["job"], r["gen"]))
                  for r in leases if r["mask"] & bit]
        result.append(dict(id=i, jobs=jobs, leases=active, uda=current,
                           admin_drain=bool(config.get("offline", 0) & bit),
                           sharing_blocked=bool(config.get("require_shared") and current["state"]!="shared"),
                           offline=i in q["offline"], sample=samples.get(i), usable=None))
    return dict(schema=1, observed_at=time.time(), probed=False, epoch=q["epoch"], frozen=q["frozen"],
                require_shared=config.get("require_shared", False), queue_at=q["at"],
                queue_stale=view["queue_stale"], hardware_at=hw.get("at"),
                hardware_stale=view["hardware_stale"], devices=result)


def main():
    p = commands(build_parser())["admin"]
    args = p.parse_args()
    if os.geteuid() != 0:
        sys.exit("管理操作需要 root 权限")
    action=args.action
    with contextlib.ExitStack() as stack:
        if action in ("reset", "access", "direct", "restore", "backup"):
            import reset
            install_lock=stack.enter_context((reset.REGISTRY/"lock").open("a"))
            fcntl.flock(install_lock,fcntl.LOCK_EX)
        lock=stack.enter_context((PRIVATE/"admin.lock").open("a"))
        fcntl.flock(lock,fcntl.LOCK_EX)
        config=json.loads(CONTROL.read_text()) if CONTROL.exists() else {}
        if (PRIVATE/"replacement.pending").exists() and action not in ("status","audit","report","accounts"):
            raise ValueError("offline recovery incomplete, keep services stopped and inspect recovery gate")
        if (PRIVATE/"reset.json").exists() and action not in ("reset","report","accounts","status","preview","audit","recall"):
            raise ValueError("请先完成 npu-job admin reset")
        if action in ("reset","restore","resume") and not access.scheduled():
            raise ValueError("调度模式未就绪，请先核对 npu-job admin access")
        if action=="resume":
            if access.GATE.exists():
                raise ValueError("维护门仍处于关闭状态")
            access.verify_acls(SITE, {})
            if access.read(access.STATE)["require_shared"] and access.sharing(SITE):
                raise ValueError("设备共享状态未确认")
        if action in ("access", "direct"):
            result=access.execute(args)
            if args.dry_run or not (getattr(args,"mode",None) or getattr(args,"operation",None)):
                print(json.dumps(result,ensure_ascii=False,indent=2))
                return
        elif action=="reset":
            result=reset.execute(args,audit)
        elif action=="report":
            if args.hours<=0:
                p.error("--hours must be positive")
            end=time.time()
            with contextlib.closing(sqlite3.connect(f"file:{PRIVATE}/jobs.sqlite?mode=ro",uri=True)) as db:
                start=end-args.hours*3600
                if not args.include_tests:
                    closed=db.execute("SELECT MAX(at) FROM event WHERE kind='trial_closed'").fetchone()[0]
                    if closed is not None:
                        start=max(start,closed)
                result=reporting.summarize(db,start,end)
                result["include_archived_tests"]=args.include_tests
        elif action=="accounts":
            result=[]
            for gate in sorted((BASE/"admission").glob("user-*")):
                uid=int(gate.name[5:])
                tier,elevated,opened=authorized(uid)
                result.append(dict(user=pwd.getpwuid(uid).pw_name,uid=uid,tier=tier,elevated=elevated,
                                   opened=opened,default_qos="standard",allowed_qos=[q for q,(n,_) in QOS.items() if entitled(tier,elevated,n)]))
        elif action=="audit":
            result=audit()
        elif action=="device-health":
            result=device_health(config)
        elif action=="sharing-check":
            if not config.get("frozen"):
                raise ValueError("pause new allocations before changing the sharing check")
            config["require_shared"]=args.mode=="on"
            publish(CONTROL,json.dumps(config),0o600)
            result=dict(require_shared=config["require_shared"], blocked=node.sharing_blocks(config))
        elif action in ("status","preview"):
            result=json.loads((RUN/"queue.json").read_text())
            if action=="preview":
                uid=pwd.getpwnam(args.user).pw_uid
                result={"account":authorized(uid),"jobs":[j for j in result["jobs"] if j["uid"]==uid]}
        elif action=="backup":
            if args.portable and (not args.cold or not access.scheduled()):
                raise ValueError("--portable requires --cold in scheduled mode")
            if args.keep_maintenance and not args.cold:
                raise ValueError("--keep-maintenance requires --cold")
            result=cold_backup(args.folder,args.keep_maintenance,args.portable) if args.cold else backup(args.folder)
        elif action=="restore":
            if args.replacement is not None and not re.fullmatch("[a-f0-9]{64}",args.replacement):
                raise ValueError("invalid replacement SHA256")
            if args.snapshot and (args.replacement or not re.fullmatch("[a-f0-9]{64}",args.snapshot)):
                raise ValueError("specify one valid snapshot digest")
            if args.source_offline and not args.replacement:
                raise ValueError("--source-offline is for replacement only")
            if args.apply and args.replacement and not args.source_offline:
                raise ValueError("isolate the old controller and confirm --source-offline")
            result=restore(args.folder,args.replacement,args.apply,args.target_epoch,args.snapshot)
            if not args.apply:
                print(json.dumps(result,ensure_ascii=False,indent=2))
                return
        elif action in ("pause","resume","drain","undrain"):
            if action in ("pause","resume"):
                config["frozen"]=action=="pause"
            else:
                devices={int(i) for i in args.ids.split(",")}
                if not devices or min(devices)<0 or max(devices)>=SITE["devices"]: raise ValueError("Device ID outside configured inventory")
                mask=sum(1<<d for d in devices)
                old=config.get("offline",0)
                config["offline"]=old|mask if action=="drain" else old & ~mask
            publish(CONTROL,json.dumps(config),0o600)
            result=config
        elif action=="recall":
            request(action,args.job)
            result=dict(recall=args.job)
        else:
            tier,e,o=authorized(pwd.getpwnam(args.user).pw_uid)
            if action=="enroll": tier=args.tier
            if not tier: raise ValueError("enroll this user first")
            if action=="grant" and tier==1: raise ValueError("该账户已通过 --tier 1 获准长期使用全部四个 QoS")
            if action in ("grant","revoke"): e=action=="grant"
            if action in ("open","close"): o=action=="open"
            result=save_account(args.user,tier,e,o)
        if action not in ("status","preview","audit","report","accounts","reset","device-health"):
            with (PRIVATE/"admin.jsonl").open("a") as f:
                print(json.dumps(dict(at=time.time(),action=action,args=vars(args),result=result)),file=f)
        print(json.dumps(result,ensure_ascii=False,indent=2))


if __name__=="__main__":
    try: main()
    except (OSError,KeyError,ValueError,RuntimeError,subprocess.SubprocessError) as err:
        sys.exit(str(err))
