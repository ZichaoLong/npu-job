"""Drained standalone reset. The persistent admission gate is the commit boundary.

A fresh ledger and spool use a new namespace. The original managed InnoDB
schema and grants remain in place. Restore and check the dump in a scratch DB
before importing the desired dataset in one transaction. File operations have
a separate, durable rollback journal. Never rewind once admission has opened.
"""
import contextlib
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import sqlite3
import struct
import pwd
import subprocess
import time

from common import BASE, BIN, RUN, publish
from settings import SITE, EPOCH_FILE, current_epoch
from service import cmd
from unified import require_scope
import reporting

PRIVATE = BASE / "private"
CTLD = Path("/var/lib/slurm/ctld")
SPOOL = Path("/var/spool/slurmd")
REGISTRY = Path("/var/lib/npu-job-installer")
ARCHIVES = Path("/var/backups/npu-job")
JOURNAL = PRIVATE / "reset.json"
GATE = BASE / "admission/maintenance"
BLOCKED = "reset closed"
TRIAL = "reset trial"
LEDGER = PRIVATE / "jobs.sqlite"
UNITS = ("slurmdbd", "npu-job-watchdog", "slurmctld", "slurmd", "npu-job-scheduler")
CLUSTER = SITE["cluster"]
DB = CLUSTER + "_slurm_acct"
JOB = CLUSTER + "_job_table"
# Slurm 25.11.9 standalone schema. Refuse even a single unknown table.
POLICY = {"acct_coord_table", "acct_table", "clus_res_table", "cluster_table",
          "convert_version_table", "federation_table", "qos_table", "res_table",
          "table_defs_table", "tres_table", "user_table", CLUSTER+"_assoc_table", CLUSTER+"_wckey_table"}
HISTORY = {CLUSTER+"_"+s+"_table" for s in (
    "event", "job_env", "job_script", "job", "last_ran", "resv", "step", "suspend")}
HISTORY.update(CLUSTER+"_"+prefix+"usage_"+period+"_table"
               for prefix in ("", "assoc_", "qos_", "wckey_") for period in ("hour", "day", "month"))
TABLES = POLICY | HISTORY | {"txn_table"}
MYSQL = ["/usr/bin/mariadb", "--protocol=SOCKET", "--connect-timeout=5", "-N", "-B"]
ID_PATTERN = r"[0-9]{8}-[0-9]{6}-[0-9a-f]{12}"


def require(condition, message):
    if not condition:
        raise ValueError(message)


def read(path):
    return json.loads(path.read_text())


def store(path, data):
    publish(path, json.dumps(data, ensure_ascii=False, sort_keys=True, indent=2)+"\n", 0o600)


def remove(path):
    path.unlink(missing_ok=True)
    fd = os.open(path.parent, os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def sha(path):
    with path.open("rb") as f:
        h = hashlib.sha256()
        for block in iter(lambda: f.read(1024*1024), b""):
            h.update(block)
    return h.hexdigest()


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def sql(query, db=DB):
    return subprocess.check_output([*MYSQL, db, "-e", query], timeout=600, text=True).strip()


def schema(db):
    records = sql("SELECT table_name,engine FROM information_schema.tables "
                  "WHERE table_schema=DATABASE()", db).splitlines()
    require(set(records) == {name+"\tInnoDB" for name in TABLES}, "unsupported or shared accounting schema")
    require(sql("SELECT name FROM cluster_table", db) == CLUSTER, "expected exactly one cluster")
    require(sql("SELECT routine_name FROM information_schema.routines WHERE routine_schema=DATABASE()",db)
            in ("","get_parent_limits"), "unexpected stored routines")
    for kind, field in (("triggers","trigger_schema"),
                        ("events","event_schema"),("referential_constraints","constraint_schema")):
        require(sql(f"SELECT count(*) FROM information_schema.{kind} WHERE {field}=DATABASE()", db)=="0",
                "unexpected database objects: "+kind)


def checksums(db):
    names = ",".join(sorted(TABLES))
    values = {}
    for line in sql(f"CHECKSUM TABLE {names} EXTENDED", db).splitlines():
        name, check = line.split("\t")
        values[name.split(".")[-1]] = int(check)
    require(set(values)==TABLES, "incomplete table checksums")
    return values


def dump(path, only_policy=False):
    args = ["/usr/bin/mariadb-dump", "--protocol=SOCKET", "--single-transaction",
            "--quick", "--routines", "--hex-blob", "--skip-triggers", "--skip-comments"]
    if only_policy:
        args += ["--ignore-table="+DB+"."+name for name in sorted(HISTORY)]
    with path.open("xb") as out:
        subprocess.run([*args, DB], stdout=out, check=True, timeout=1800)
        if only_policy:
            subprocess.run([*args, "--no-data", DB, *sorted(HISTORY)], stdout=out, check=True, timeout=180)
        os.fsync(out.fileno())


@contextlib.contextmanager
def staging(path, stage):
    require(re.fullmatch("npu_restore_[0-9a-f]{24}",stage), "invalid private scratch database")
    collation = sql("SELECT DEFAULT_COLLATION_NAME FROM information_schema.schemata WHERE schema_name=DATABASE()")
    require(re.fullmatch("[a-zA-Z0-9_]+", collation), "unknown accounting collation")
    sql(f"CREATE DATABASE {stage} COLLATE {collation}")
    try:
        with path.open("rb") as f:
            subprocess.run([*MYSQL, "--binary-mode", stage], stdin=f, check=True, timeout=1800)
        schema(stage)
        yield checksums(stage)
    finally:
        sql(f"DROP DATABASE {stage}")


def import_data(folder, fresh, stage):
    metadata = verify(folder)
    schema(DB)
    source = "empty.sql" if fresh else "accounting.sql"
    with staging(folder/source, stage) as expected:
        original = metadata["tables"]
        require(all(v==original[k] for k,v in expected.items() if not fresh or k not in HISTORY),
                "accounting restore differs from original")
        if fresh:
            require(all(sql(f"SELECT COUNT(*) FROM {name}",stage)=="0" for name in HISTORY),
                    "staging database contains accounting history")
            require(checksums(DB)==original, "accounting changed after snapshot")
        # No DDL on the managed database. A lost connection before COMMIT rolls back.
        statements = ["SET SESSION sql_mode='NO_AUTO_VALUE_ON_ZERO'", "START TRANSACTION"]
        for name in sorted(HISTORY if fresh else TABLES):
            statements.extend([f"DELETE FROM {name}", f"INSERT INTO {name} SELECT * FROM {stage}.{name}"])
        sql(";\n".join(statements+["COMMIT"]))
        require(checksums(DB)==expected, "import verification failed")


def sequence(path):
    # Read-only, version-pinned Slurm job_state header (packed string, protocol, time, sequence).
    with path.open("rb") as f:
        raw = f.read(35)
    require(len(raw)==35 and raw[:23]==struct.pack(">I",17)+b"PROTOCOL_VERSION\0\x2c\x00",
            "unrecognized Slurm job_state header")
    # A new controller persists 0 until it makes the first submission.
    # Slurm clamps it to FirstJobId (=1, checked in snapshot).
    return max(1, struct.unpack(">I",raw[31:35])[0])


def ledger(path):
    with contextlib.closing(sqlite3.connect("file:"+str(path)+"?mode=ro",uri=True)) as db:
        state = json.loads(db.execute("SELECT data FROM state WHERE id=1").fetchone()[0])
        require(not state["jobs"], "scheduler jobs remain in durable state")
        count = db.execute("SELECT count(*) FROM event WHERE kind='submit'").fetchone()[0]
        return dict(submissions=count,usage_users=len(state["usage"]),age_users=len(state.get("start_age_history",{})))


def normalized():
    """Compare live associations including internal IDs, user defaults and limits."""
    fields = dict(association="ID,Cluster,Account,User,Partition,QOS,DefaultQOS,MaxJobs,MaxSubmitJobs,MaxJobsAccrue",
                  user="User,DefaultAccount,AdminLevel", qos="ID,Name,Flags,MaxSubmitJobsPU,Priority",
                  tres="ID,Type,Name")
    return {name:sorted(cmd("sacctmgr","-nP","list",name,"format="+cols).splitlines())
            for name,cols in fields.items()}


def gate():
    return GATE.read_text().strip() if GATE.exists() else None


def policy_snapshot():
    files = [Path("/etc/npu-job/site.json"), REGISTRY/"manifest.json", PRIVATE/"control.json", PRIVATE/"access.json", BASE/"admission/access"]
    files += list(Path("/etc/slurm").glob("*"))
    files += list((BASE/"admission").glob("user-*")) + list((BASE/"public").glob("open-*"))
    return {str(p):sha(p) for p in files if p.is_file()}


def accounting_count():
    return int(sql(f"SELECT COUNT(*) FROM {JOB}"))


def drained(audit):
    for unit in UNITS:
        subprocess.run(["systemctl","is-active","--quiet",unit],check=True,timeout=10)
    require(not cmd("squeue","-a","-h","-o","%i").strip(), "drain the Slurm queue before reset")
    report = audit()
    require(report["status"]=="ok" and not report["native_jobs"] and not report["site_jobs"],
            "need fresh empty queues and a clean audit")
    view = read(RUN/"queue.json")
    require(not view.get("pause_reason") and view.get("epoch")==current_epoch(), "scheduler is not ready")
    require(not any((PRIVATE/"node/active").glob("[0-9]*")) and not any((BASE/"grants").glob("[0-9]*")),
            "active lease or grant remains")
    require(not any(SPOOL.glob("job[0-9]*")) and not any(require_scope(SITE).glob("job_[0-9]*")),
            "job files or cgroups remain on the compute node")
    require(cmd("scontrol","show","reservation","-o").strip() in ("","No reservations in the system")
            and not cmd("strigger","--get","--noheader").strip(), "active reservation or trigger")
    require(set(cmd("sinfo","-a","-h","-o","%a|%T").lower().splitlines())=={"up|idle"},
            "expected idle node and available partitions")
    require(re.search(r"DBD Agent queue size:\s+0\b",cmd("sdiag")), "pending accounting messages")
    require(not any((BASE/"admission/tickets").iterdir()),"clear unused test tickets before reset")
    for line in Path("/proc/self/mountinfo").read_text().splitlines():
        target = Path(line.split()[4])
        require(not any(root==target or root in target.parents for root in (CTLD,SPOOL,PRIVATE/"node")),
                "unexpected mount in job state")


def snapshot(audit):
    install = read(REGISTRY/"manifest.json")
    require(install["phase"]=="installed" and install["profile"]["role"]=="standalone" and
            install["backend"]["db"]==DB, "requires a managed standalone database")
    conf = Path("/etc/slurm/slurmdbd.conf").read_text().splitlines()
    require(all(line in conf for line in ("StorageLoc="+DB,"StorageHost=localhost",
            "StorageType=accounting_storage/mysql")), "unmanaged slurmdbd storage")
    config = cmd("scontrol","show","config")
    for key,value in (("FirstJobId","1"), ("StateSaveLocation",str(CTLD)), ("SlurmdSpoolDir",str(SPOOL))):
        require(re.search(r"(?m)^"+key+r"\s*=\s*"+re.escape(value)+r"\s*$",config), "unexpected "+key)
    require(cmd("scontrol","--version").strip()=="slurm 25.11.9", "unsupported Slurm version")
    require("reset trial" in Path("/etc/slurm/job_submit.lua").read_text(), "upgrade the admission plugin first")
    for path in ("/etc/slurm/slurm.conf", "/etc/slurm/slurmdbd.conf", "/etc/slurm/job_submit.lua"):
        require(install["files"][path]["sha"]==sha(Path(path)), "configuration drift: "+path)
    schema(DB)
    drained(audit)
    for path in (PRIVATE/"node", CTLD, SPOOL, BASE/"grants"):
        require(path.is_dir() and not path.is_symlink() and not path.is_mount(), "unsupported state path: "+str(path))
    size = int(sql("SELECT SUM(data_length+index_length) FROM information_schema.tables WHERE table_schema=DATABASE()"))
    volume = sum(p.stat().st_size for root in (CTLD,SPOOL,PRIVATE) for p in root.rglob("*") if p.is_file())
    needed = 6*size + 3*volume + 512*1024*1024
    for target in (ARCHIVES if ARCHIVES.exists() else Path("/var"), Path(sql("SELECT @@datadir"))):
        require(shutil.disk_usage(target).free>needed, "insufficient archive or staging space")
    accounts = {}
    for path in (BASE/"admission").glob("user-*"):
        uid = int(path.name[5:])
        name = pwd.getpwuid(uid).pw_name
        flags = path.read_text().split()
        require(len(flags)==3 and (flags[2]=="1")== (BASE/"public"/f"open-{uid}").exists(),
                "invalid admission record for "+name)
        accounts[name] = uid
    identity = sql("SELECT CONCAT(name,'|',id) FROM cluster_table")
    require((CTLD/"clustername").read_text().strip()==identity, "controller and accounting cluster IDs differ")
    return dict(cluster=CLUSTER, cluster_id=identity, version=install["version"], epoch=current_epoch(), owners=accounts,
                next_id=sequence(CTLD/"job_state"), accounting=accounting_count(),
                **ledger(LEDGER), settings=policy_snapshot(), associations=normalized(),
                partitions=sorted(cmd("scontrol","-o","show","partition").splitlines()))


def view(info):
    return {k:v for k,v in info.items() if k not in ("settings","associations","partitions","owners")}


def describe(info):
    return dict(**view(info), accounts=len(list((BASE/"admission").glob("user-*"))),
                archive=str(ARCHIVES), token=fingerprint(info)[:24],
                reset=["JobID → 1","作业与作业步历史","近期卡时与排队历史","节点运行记录"],
                keep=["账户与 QoS","设备与调度配置","用户文件及容器","运维审计"])


def files(folder):
    result = {}
    for p in sorted(folder.rglob("*")):
        if p==folder/"checksums.json":
            continue
        name = str(p.relative_to(folder))
        if p.is_symlink():
            result[name] = "link:"+os.readlink(p)
        elif p.is_file():
            result[name] = sha(p)
        elif p.is_dir():
            result[name] = "directory"
        else:
            raise ValueError("unexpected archive object: "+name)
    return result


def verify(folder):
    require(folder.parent==ARCHIVES and re.fullmatch(ID_PATTERN,folder.name) and not folder.is_symlink(),
            "invalid archive ID")
    require(folder.stat().st_uid==0 and not folder.stat().st_mode & 0o077, "unsafe archive permissions")
    require(files(folder)==read(folder/"checksums.json"), "archive checksum mismatch")
    return read(folder/"manifest.json")


def save_phase(tx, phase, **values):
    tx.update(phase=phase, **values)
    store(JOURNAL, tx)
    with (PRIVATE/"admin.jsonl").open("a") as log:
        print(json.dumps(dict(action="reset", at=time.time(), phase=phase, archive=tx["archive"],
                              epoch=tx["epoch"])), file=log, flush=True)
        os.fsync(log.fileno())


def archive_id():
    return time.strftime("%Y%m%d-%H%M%S-")+secrets.token_hex(6)


def private_root():
    ARCHIVES.mkdir(mode=0o700,parents=True,exist_ok=True)
    require(ARCHIVES.resolve()==ARCHIVES and ARCHIVES.stat().st_uid==0
            and not ARCHIVES.stat().st_mode & 0o077, "require private root-owned archive directory")


def copy(src, dest):
    subprocess.run(["cp","-a","--",src,dest],check=True)


def archive(folder, info, stage):
    folder.mkdir(mode=0o700)
    for path, name in ((CTLD,"controller"), (SPOOL,"spool"), (PRIVATE/"node","node"),
                       (BASE/"public","public"), (BASE/"admission","admission"),
                       (Path("/etc/slurm"),"slurm"), (Path("/etc/npu-job"),"configuration"),
                       (REGISTRY/"manifest.json","installation.json"), (PRIVATE/"control.json","control.json"),
                       (PRIVATE/"admin.jsonl","admin.jsonl")):
        if path.exists():
            copy(path, folder/name)
    remove(folder/"admission/maintenance")
    with contextlib.closing(sqlite3.connect("file:"+str(LEDGER)+"?mode=ro",uri=True)) as src, \
            contextlib.closing(sqlite3.connect(folder/"jobs.sqlite")) as db:
        src.backup(db)
        db.execute("PRAGMA journal_mode=DELETE")
        require(db.execute("PRAGMA integrity_check").fetchall()==[("ok",)], "ledger check failed")
        start = db.execute("SELECT MIN(at) FROM event").fetchone()[0] or time.time()
        store(folder/"report.json", reporting.summarize(db, start, time.time()))
    require(ledger(folder/"jobs.sqlite")==ledger(LEDGER), "ledger backup differs")
    values = checksums(DB)
    dump(folder/"accounting.sql")
    dump(folder/"empty.sql", only_policy=True)
    with staging(folder/"accounting.sql",stage) as restored:
        require(restored==values, "failed to restore the complete accounting dump in isolation")
    metadata = dict(site=info, tables=values, archived_at=time.time(), native=cmd("scontrol","--version").strip())
    store(folder/"manifest.json",metadata)
    store(folder/"checksums.json",files(folder))
    subprocess.run(["sync","-f",folder],check=True)
    verify(folder)


def stop():
    for unit in reversed(UNITS):
        subprocess.run(["systemctl","stop",unit],timeout=150,check=True)
    for unit in UNITS:
        state = subprocess.check_output(["systemctl","show",unit,"-p","ActiveState","--value"],text=True)
        if state.strip()=="failed":
            subprocess.run(["systemctl","reset-failed",unit], check=True)
        else:
            require(state.strip()=="inactive", "service not fully stopped: "+unit)
    require(not any((PRIVATE/"node/active").glob("[0-9]*")) and not any((BASE/"grants").glob("[0-9]*")),
            "new node state detected")
    require(not any(SPOOL.glob("job[0-9]*")), "job files remain")
    if (CTLD/"dbd.messages").exists():
        require((CTLD/"dbd.messages").stat().st_size==0,"undelivered Slurm accounting messages")
    for record in Path("/proc").glob("[0-9]*/comm"):
        try:
            if record.read_text().strip() in ("slurmd","slurmdbd","slurmctld") and (record.parent/"exe").exists():
                raise ValueError("unmanaged Slurm daemon still running")
        except (FileNotFoundError, ProcessLookupError):
            continue


def restart(audit):
    # Recreate an empty watchdog before slurmd can accept any allocation.
    if subprocess.run(["systemctl","is-active","--quiet",UNITS[-1]]).returncode:
        (RUN/"queue.json").unlink(missing_ok=True)
    for unit in UNITS:
        subprocess.run(["systemctl","start",unit],check=True,timeout=150)
        if unit=="slurmdbd":
            for _ in range(60):
                try:
                    if "is UP" in cmd("sacctmgr","ping"):
                        break
                except RuntimeError:
                    pass
                time.sleep(.5)
            else:
                raise ValueError("accounting did not start")
    limit = time.monotonic()+80
    while True:
        if subprocess.run(["systemctl","is-failed","--quiet","slurmctld"]).returncode==0:
            raise RuntimeError("slurmctld exited during initialization. Check journalctl and use reset --recover")
        try:
            if (CTLD/"job_state").exists():
                drained(audit)
                return
            if time.monotonic()+60 < limit and (RUN/"queue.json").exists():
                # On a pristine controller the first periodic save can be minutes away.
                # A clean stop writes the native sequence without consuming a number.
                subprocess.run(["systemctl","restart","slurmctld"],check=True,timeout=150)
                limit = time.monotonic()+60
        except (ValueError,RuntimeError,FileNotFoundError,subprocess.CalledProcessError):
            if time.monotonic()>=limit:
                raise
        if time.monotonic()>=limit:
            raise ValueError("no persisted job_state after controller restart")
        time.sleep(1)


def replace_state(folder, epoch, fresh):
    # Only these drained product-owned trees are replaced. No user paths.
    for path, name in ((CTLD,"controller"),(SPOOL,"spool"),(PRIVATE/"node","node")):
        if path.exists():
            require(not path.is_mount() and not path.is_symlink(), "unsafe state path")
            shutil.rmtree(path)
        if not fresh:
            copy(folder/name,path)
        else:
            origin = (folder/name).stat()
            path.mkdir(mode=0o700)
            os.chown(path,origin.st_uid,origin.st_gid)
            os.chmod(path,origin.st_mode&0o777)
            if path==PRIVATE/"node":
                for child in ("active","plans","stops","released"):
                    (path/child).mkdir(mode=0o700)
            if path==CTLD:
                # In Slurm 25.11 an existing clustername makes missing assoc_usage
                # fatal. The controller must regenerate clustername from SlurmDBD.
                if (folder/name/"part_state").exists():
                    copy(folder/name/"part_state",path/"part_state")
    for suffix in ("-shm","-wal","-journal",""):
        (PRIVATE/("jobs.sqlite"+suffix)).unlink(missing_ok=True)
    if not fresh:
        copy(folder/"jobs.sqlite",LEDGER)
        LEDGER.chmod(0o600)
    if epoch=="initial":
        remove(EPOCH_FILE)
    else:
        publish(EPOCH_FILE,epoch+"\n")
    for path in (PRIVATE, CTLD, SPOOL):
        subprocess.run(["sync","-f",path],check=True)


def validate(tx, audit, fresh):
    folder = ARCHIVES/tx["archive"]
    previous = verify(folder)["site"]
    now = snapshot(audit)
    expected = dict(previous)
    if fresh:
        expected.update(next_id=1,epoch=tx["epoch"],accounting=0,submissions=0,usage_users=0,age_users=0)
        require(not cmd("sacct","-X","-a","-D","-n","-S","1970-01-02","-o","JobID").strip(),
                "unexpected Slurm history")
        for d in ("active","released","plans","stops"):
            require(not any((PRIVATE/"node"/d).iterdir()), "unexpected node receipts: "+d)
    different = [k for k in expected if now.get(k)!=expected[k]]
    require(not different, "post-switch fields differ: "+", ".join(different))
    return now


def release(tx):
    # No rollback paths beyond this durable decision, including crash recovery.
    save_phase(tx,"opening")
    require(gate() in (BLOCKED,None), "unexpected maintenance gate")
    remove(GATE)
    remove(JOURNAL)
    return dict(phase="open",archive=tx["archive"],epoch=current_epoch())


def stable(tx):
    phase = tx["phase"]
    return phase in ("ready","restored","trial") and gate()==(TRIAL if phase=="trial" else BLOCKED)


def recover(tx, audit):
    if tx["phase"]=="opening":
        return release(tx)
    require(gate() in (BLOCKED,TRIAL) or (tx["phase"]=="preparing" and gate() is None),
            "admission fence is missing, refusing to rewind")
    publish(GATE,BLOCKED+"\n")
    stage = tx["stage"]
    require(re.fullmatch("npu_restore_[0-9a-f]{24}",stage), "invalid private scratch database")
    if tx["phase"] in ("preparing","stopping","saving"):
        # No live files or data have been replaced at these phases.
        if tx["phase"]!="preparing":
            restart(audit)
        if tx["phase"]=="saving":
            sql("DROP DATABASE IF EXISTS "+stage)
        if tx.get("previous"):
            store(JOURNAL,tx["previous"])
            return dict(phase="restored")
        return release(tx)
    if tx["phase"]=="restored":
        validate(tx,audit,False)
        return dict(phase="restored",archive=tx["archive"])
    if tx["phase"]=="trial":
        if any(subprocess.run(["systemctl","is-active","--quiet",unit]).returncode for unit in UNITS):
            restart(audit)
        trial = snapshot(audit)
        save_phase(tx,"saving-trial",trial=trial)
    if tx["phase"]=="saving-trial":
        stop()
        tx["trial"]["next_id"] = sequence(CTLD/"job_state")
        tx["trial"]["accounting"] = accounting_count()
        trial_id = archive_id()
        sql("DROP DATABASE IF EXISTS "+stage)
        archive(ARCHIVES/trial_id, tx["trial"], stage)
        save_phase(tx,"restoring",trial_archive=trial_id)
    if tx["phase"]=="ready":
        # The closed gate has never accepted a trial. Do not require a
        # working new controller in order to restore the previous one.
        require(accounting_count()==0 and (not LEDGER.exists() or ledger(LEDGER)["submissions"]==0),
                "unexpected submissions in a held reset")
    require(tx["phase"] in ("switching","ready","restoring"), "unknown reset phase")
    folder = ARCHIVES/tx["archive"]
    original = verify(folder)["site"]
    require(original["settings"]==policy_snapshot(), "site configuration changed during reset")
    save_phase(tx,"restoring")
    stop()
    sql("DROP DATABASE IF EXISTS "+stage)
    import_data(folder,False,stage)
    replace_state(folder,original["epoch"],False)
    restart(audit)
    info = validate(tx,audit,False)
    save_phase(tx,"restored")
    return dict(phase="restored",archive=tx["archive"],trial_archive=tx.get("trial_archive"),
                next_step="npu-job admin reset --open", **view(info))


def apply(args, audit, before, previous):
    require(secrets.compare_digest(args.apply, fingerprint(before)[:24]),"preview changed, run npu-job admin reset again")
    private_root()
    tx = dict(archive=archive_id(),epoch=secrets.token_hex(16),stage="npu_restore_"+secrets.token_hex(12),
              previous=previous)
    folder = ARCHIVES/tx["archive"]
    save_phase(tx,"preparing")
    publish(GATE,BLOCKED+"\n")
    try:
        require(snapshot(audit)==before, "state changed during admission closure")
        save_phase(tx,"stopping")
        stop()
        save_phase(tx,"saving")
        require(ledger(LEDGER)=={k:before[k] for k in ("submissions","usage_users","age_users")}
                and before["accounting"]==accounting_count(), "job state changed during stop")
        before["next_id"] = sequence(CTLD/"job_state")
        archive(folder,before,tx["stage"])
        require(before["settings"]==policy_snapshot(), "configuration changed during backup")
        save_phase(tx,"switching")
        import_data(folder,True,tx["stage"])
        replace_state(folder,tx["epoch"],True)
        restart(audit)
        result = validate(tx,audit,True)
        save_phase(tx,"trial" if args.trial else "ready")
        if args.trial:
            publish(GATE,TRIAL+"\n")
        if args.hold:
            return dict(phase=tx["phase"],archive=tx["archive"],**view(result))
        return dict(**release(tx),next_id=result["next_id"])
    except BaseException:
        if tx["phase"] in ("preparing","stopping","saving"):
            recover(tx,audit)
        raise


def execute(args, audit):
    tx = read(JOURNAL) if JOURNAL.exists() else None
    if args.archives:
        entries = []
        for p in sorted(ARCHIVES.glob("*")):
            if re.fullmatch(ID_PATTERN,p.name) and not p.is_symlink():
                m = read(p/"manifest.json") if (p/"checksums.json").is_file() else {}
                entries.append(dict(id=p.name,archived_at=m.get("archived_at"),**view(m.get("site",{}))))
        return dict(current=current_epoch(),maintenance=tx["phase"] if tx else None,archives=entries)
    if args.check:
        require(re.fullmatch(ID_PATTERN,args.check), "invalid archive ID")
        m = verify(ARCHIVES/args.check)
        return dict(archive=args.check,verified=True,site=view(m["site"]),report=read(ARCHIVES/args.check/"report.json"))
    if args.recover:
        require(tx, "no pending reset to recover")
        return recover(tx,audit)
    if args.open:
        require(tx and stable(tx) and tx["phase"]!="trial", "no verified batch to open")
        result = validate(tx,audit,tx["phase"]=="ready")
        return dict(**release(tx),next_id=result["next_id"])
    require(args.apply or not (args.hold or args.trial), "--hold or --trial requires --apply")
    require(not args.trial or args.hold, "--trial requires --hold")
    if tx:
        require(stable(tx) and tx["phase"]=="restored",
                "pending reset: "+tx["phase"]+"; inspect --archives and use --recover or --open")
    else:
        require(gate() is None, "separate maintenance in progress")
    info = snapshot(audit)
    if not args.apply:
        return describe(info)
    return apply(args,audit,info,tx)
