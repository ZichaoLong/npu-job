"""Operations limited to the single-node Slurm backend and its dedicated state."""
import fcntl
import grp
import json
import os
from pathlib import Path
import platform
import pwd
import re
import shutil
import stat
import subprocess
import time

from unified import ROOT, membership, parent, require_scope
from layout import BACKEND_UNITS, BASE, BIN, CPU_FIELDS, RPM_NAME, STATE, WEB_UNITS, device_paths

def run(*args, stdin=None, timeout=100):
    proc=subprocess.run([str(x) for x in args],input=stdin,text=True,capture_output=True,timeout=timeout)
    if proc.returncode:
        raise RuntimeError(f"{args[0]} {args[1:]}: {(proc.stderr or proc.stdout).strip()}")
    return proc.stdout.strip()

def ok(*args):
    return subprocess.run(args,capture_output=True,timeout=25).returncode==0

def sql(query):
    return run("mariadb","-NB","--raw","--protocol=socket","-e",query)

def present(name, kind):
    try:
        (pwd.getpwnam if kind=="user" else grp.getgrnam)(name)
        return True
    except KeyError:
        return False

def acl(path):
    return run("getfacl","-cp",path)

def original_acl(file):
    blocks=Path(file).read_text().strip().split("\n\n")
    return {b.splitlines()[0].removeprefix("# file: "): "\n".join(l for l in b.splitlines() if not l.startswith("#")) for b in blocks}

def validate_device(path, site, installing):
    if not stat.S_ISCHR(os.stat(path).st_mode) or pwd.getpwuid(os.stat(path).st_uid).pw_name not in ("root","HwHiAiUser",*site["direct_owners"]):
        raise ValueError(f"{path}: unexpected type or driver owner")
    named=set()
    lines={line.split()[0] for line in acl(path).splitlines()}
    for line in lines:
        kind,name,perms=line.split(":")
        if kind=="user" and name:
            if name not in site["direct_owners"] or perms!="rw-": raise ValueError(f"{path}: unexpected ACL {line}")
            named.add(name)
        if kind=="other" or kind=="group":
            if kind=="group" and name=="npu-job-device" and not installing and perms=="rw-": continue
            if perms!="---": raise ValueError(f"{path}: unexpected ACL {line}")
    if not installing and "group:npu-job-device:rw-" not in lines:
        raise ValueError(f"{path}: missing job group ACL")
    if named!=set(site["direct_owners"]) or ((named or not installing) and "mask::rw-" not in lines):
        raise ValueError(f"{path}: provision the site's direct-owner baseline first")

def verify_empty_group():
    if present("npu-job-device","group"):
        group=grp.getgrnam("npu-job-device")
        if group.gr_mem or any(u.pw_gid==group.gr_gid for u in pwd.getpwall()):
            raise ValueError("npu-job-device must have no NSS members or primary-group users")

def check_resource_pool(site):
    membership("self")
    if any(" - cgroup " in line for line in Path("/proc/self/mountinfo").read_text().splitlines()):
        raise ValueError("legacy and hybrid cgroup mounts are unsupported")
    available = (ROOT / "cgroup.controllers").read_text().split()
    if site["resource_pool"] == "host":
        return
    for action in ("is-active", "is-enabled"):
        if not ok("systemctl", action, "--quiet", "npu-job-dev-cpuset.service"):
            raise ValueError("configure and enable the unified shared resource pool before Slurm")
    pool = ROOT / parent(site)
    if not {"cpuset", "memory"}.issubset(available):
        raise ValueError("missing unified cpuset or memory controller")
    if "cpuset" not in (pool / "cgroup.subtree_control").read_text().split():
        raise ValueError("the shared pool must propagate the cpuset controller")
    cpus = (pool / "cpuset.cpus.effective").read_text().strip()
    if not cpus or cpus == (ROOT / "cpuset.cpus.effective").read_text().strip():
        raise ValueError("shared pool requires an effective CPU reservation")
    limit = pool / "memory.max"
    physical = int(re.search(r'^MemTotal:\s+(\d+)', Path("/proc/meminfo").read_text(), re.M)[1]) * 1024
    if not limit.is_file() or int(limit.read_text()) >= physical:
        raise ValueError("configure the shared development memory limit first")

def preflight(site, fresh, rpm):
    if site["direct_owners"]:
        raise ValueError("use an empty direct_owners baseline and npu-job admin direct")
    os_release=Path("/etc/os-release").read_text()
    if platform.machine()!="aarch64" or not re.search(r'^ID="?hce"?$',os_release,re.M) or not re.search(r'^VERSION_ID="?2\.0"?$',os_release,re.M):
        raise ValueError("this native build requires Huawei Cloud EulerOS 2.0 aarch64")
    if run("hostname","-s")!=site["node"]: raise ValueError("site.node must match hostname -s")
    for x in ("rpm","udevadm","setfacl","getfacl","systemctl","mariadb","mariadb-dump","munge","unmunge",site["npu_smi"]):
        if not shutil.which(x): raise ValueError("missing prerequisite: "+x)
    for x in ("munge","mariadb"):
        if not ok("systemctl","is-active","--quiet",x) or not ok("systemctl","is-enabled","--quiet",x):
            raise ValueError("configure and enable this prerequisite first: "+x)
    run("unmunge",stdin=run("munge","-n")+"\n")
    check_resource_pool(site)
    for user in site["owners"]:
        if pwd.getpwnam(user).pw_uid<1000: raise ValueError("owner must be a developer identity: "+user)
    verify_empty_group()
    if present("slurm","user"):
        user=pwd.getpwnam("slurm")
        if user.pw_uid==0 or not present("slurm","group") or user.pw_gid!=grp.getgrnam("slurm").gr_gid or not user.pw_shell.endswith(("nologin","false")):
            raise ValueError("slurm service identity has unexpected credentials")
    expected=set(device_paths(site))
    if {str(x) for x in Path("/dev").glob("davinci[0-9]*")} != {x for x in expected if re.search(r'\d$',x)}:
        raise ValueError("configured Device inventory differs from /dev")
    for path in sorted(expected): validate_device(path, site, fresh)
    from adapters.cann import parse_devices
    inventory,_=parse_devices(run(site["npu_smi"],"info",timeout=15))
    if set(inventory)!=set(range(site["devices"])): raise ValueError("unexpected npu-smi inventory")
    if fresh:
        for path in STATE+[BIN.rsplit("/",1)[0],"/etc/slurm"]:
            p=Path(path)
            if p.is_symlink() or p.exists() and (not p.is_dir() or any(p.iterdir())): raise ValueError("unmanaged state: "+path)
        for unit in BACKEND_UNITS+WEB_UNITS:
            if run("systemctl","show","-p","LoadState","--value",unit)!="not-found":
                raise ValueError("unmanaged service: "+unit)
        if ok("rpm","-q","slurm-npu-job") or site["cluster"]+"_slurm_acct" in sql("SHOW DATABASES").splitlines():
            raise ValueError("existing RPM or accounting database requires explicit adoption")
        run("rpm","-U","--test",rpm)
    if sql("SELECT COUNT(*) FROM mysql.user WHERE user='slurm' AND host='localhost'")!="0" and "unix_socket" not in sql("SHOW CREATE USER 'slurm'@'localhost'"):
        raise ValueError("existing MariaDB service identity does not use unix_socket authentication")

def make_plan(site, adopt=False, baseline=None):
    before=original_acl(baseline) if adopt else {p:acl(p) for p in device_paths(site)}
    if set(before)!=set(device_paths(site)): raise ValueError("incomplete pre-Slurm device baseline")
    if adopt:
        for path,prior in before.items():
            current=[l for l in acl(path).splitlines() if not l.startswith("group:npu-job-device:")]
            if current!=prior.splitlines(): raise ValueError("historical ACL no longer matches "+path)
    return dict(acls=before, db=site["cluster"]+"_slurm_acct", db_user_new=(not adopt and sql("SELECT COUNT(*) FROM mysql.user WHERE user='slurm' AND host='localhost'")=="0"),
                user_new=(not adopt and not present("slurm","user")),
                groups_new=[g for g in ("slurm","npu-job-device") if not adopt and not present(g,"group")])

def identities(info):
    for group in info["groups_new"]:
        if not present(group,"group"): run("groupadd","-r",group)
    if info["user_new"] and not present("slurm","user"):
        run("useradd","-r","-g","slurm","-M","-d","/var/lib/slurm","-s","/sbin/nologin","slurm")

def install_rpm(rpm, data):
    if not ok("rpm","-q",RPM_NAME): run("rpm","-U",rpm)
    hardware=dict(re.findall(r'(\w+)=(\d+)',run(BIN+"/../sbin/slurmd","-C").splitlines()[0]))
    for k in CPU_FIELDS:
        if k not in hardware or (int(hardware[k])<data["topology"][k] if k=="RealMemory" else int(hardware[k])!=data["topology"][k]):
            raise ValueError(f"slurmd -C differs at {k}; configured {data['topology'][k]}, detected {hardware.get(k)}")

def create_dirs():
    private=BASE+"/private"
    specs=[(BASE,0o755,"root","root"),(BASE+"/public",0o755,"root","root"),(BASE+"/grants",0o755,"root","root"),
           (BASE+"/admission",0o750,"root","slurm"),(BASE+"/admission/tickets",0o770,"root","slurm"),
           ("/var/lib/slurm/ctld",0o700,"slurm","slurm"),("/var/spool/slurmd",0o755,"root","root")]
    specs += [(x,0o700,"root","root") for x in [private,private+"/node"]+[private+"/node/"+k for k in ("active","released","plans","stops")]]
    for path,mode,user,group in specs:
        p=Path(path); p.mkdir(parents=True,exist_ok=True)
        shutil.chown(p,user=user,group=group); p.chmod(mode)

def db_pattern(db):
    return db.replace("_","\\_")

def start(site,info):
    import access
    access.initialize()
    for path in info["acls"]: run("setfacl","-m","g:npu-job-device:rw-",path)
    run("udevadm","control","--reload")
    run("systemctl","daemon-reload")
    db=info["db"]
    if not Path(BASE+"/private/jobs.sqlite").exists() and not Path(BASE+"/public/epoch").exists():
        from common import publish
        import secrets
        publish(Path(BASE+"/public/epoch"), secrets.token_hex(16)+"\n")
    sql(f"CREATE DATABASE IF NOT EXISTS `{db}`")
    if info["db_user_new"]: sql("CREATE USER IF NOT EXISTS 'slurm'@'localhost' IDENTIFIED VIA unix_socket")
    sql(f"GRANT ALL PRIVILEGES ON `{db_pattern(db)}`.* TO 'slurm'@'localhost'")
    run("systemctl","enable","--now","slurmdbd.service")
    mgr=BIN+"/sacctmgr"
    for i in range(25):
        if ok(mgr,"-n","list","cluster"): break
        time.sleep(.5)
    def ensure(kind, name, *extra):
        value=run(mgr,"-nP","list",kind,"where",{"cluster":"Cluster","account":"Account","qos":"Name"}[kind]+"="+name,"format="+{"cluster":"Cluster","account":"Account","qos":"Name"}[kind])
        if name not in value.splitlines(): run(mgr,"-i","add",kind,name,*extra)
    ensure("cluster",site["cluster"])
    ensure("account","shared","cluster="+site["cluster"])
    configure_qos()
    run(mgr,"-i","modify","account","shared","where","cluster="+site["cluster"],
        "set","qos=primary-wait,primary-preempt,priority,standard")
    run("systemctl","enable","--now",*BACKEND_UNITS[1:],*WEB_UNITS)
    for user in site["owners"]:
        uid=pwd.getpwnam(user).pw_uid
        if not Path(BASE+"/admission",f"user-{uid}").exists():
            run("/usr/local/bin/npu-job","admin","enroll",user,"--tier","1")


def configure_qos():
    mgr = BIN + "/sacctmgr"
    names = set(run(mgr, "-nP", "show", "qos", "format=Name").splitlines())
    for name in ("standard", "priority", "primary-wait", "primary-preempt"):
        if name not in names:
            run(mgr, "-i", "add", "qos", name)
    limit = "npu-interactive-limit"
    if limit not in names:
        run(mgr, "-i", "add", "qos", limit, "MaxSubmitJobsPU=1", "Flags=DenyOnLimit")
    current = run(mgr, "-nP", "show", "qos", "where", "name="+limit, "format=MaxSubmitJobsPU,Flags")
    if not current.startswith("1|") or "DenyOnLimit" not in current:
        raise ValueError("unexpected interactive partition limit: "+current)


def verify(site, check_rpm=True, legacy=False):
    if not legacy:
        check_resource_pool(site)
        require_scope(site)
    verify_empty_group()
    if not legacy and run("systemctl", "show", "slurmd", "-p", "Slice", "--value") != parent(site):
        raise ValueError("slurmd and slurmstepd must share the configured slice")
    for unit in BACKEND_UNITS+WEB_UNITS:
        if not ok("systemctl","is-active","--quiet",unit) or not ok("systemctl","is-enabled","--quiet",unit):
            raise ValueError("inactive or disabled service: "+unit)
    if check_rpm and not legacy: run("rpm","-V",RPM_NAME)
    if "UP" not in run(BIN+"/scontrol","ping"): raise ValueError("controller did not respond")
    state=run(BIN+"/sinfo","--noheader","-o","%N|%T")
    if site["node"]+"|" not in state or any(s in state.lower() for s in ("down","drain","unknown","invalid")):
        raise ValueError("node registration: "+state)
    admin = ["/usr/local/bin/npu-job", "admin"]
    audit=json.loads(run(*admin,"audit"))
    if audit["differences"] or audit["snapshot_age"]>8 or audit.get("fresh") is False:
        raise ValueError("scheduler audit: "+json.dumps(audit))
    for path in device_paths(site): validate_device(path,site,False)
    return audit

def fence(token):
    gate=Path(BASE+"/admission/maintenance")
    content="package removal "+token+"\n"
    with Path(BASE+"/private/admin.lock").open("a") as admin_lock:
        fcntl.flock(admin_lock,fcntl.LOCK_EX)
        if gate.exists():
            if gate.read_text()!=content: raise ValueError("site already has a separate maintenance gate")
        else:
            with gate.open("x") as f: f.write(content)
            gate.chmod(0o644)
        try:
            if run(BIN+"/squeue","-a","-h","-o","%i") or list(Path(BASE+"/private/node/active").glob("[0-9]*")):
                raise ValueError("jobs remain: wait for the queue and device leases to drain, then retry")
            q=json.loads(Path("/run/npu-job-scheduler/queue.json").read_text())
            if q["jobs"] or not 0<=time.time()-q["at"]<=8: raise ValueError("wait for a fresh empty scheduler snapshot")
            if any(Path(BASE+"/grants").glob("[0-9]*")) or any(Path(BASE+"/admission/tickets").iterdir()):
                raise ValueError("grants or admission tickets remain")
            if not re.search(r"DBD Agent queue size:\s+0\b",run(BIN+"/sdiag")):
                raise ValueError("pending accounting messages")
        except BaseException:
            if gate.is_file() and gate.read_text()==content:
                gate.unlink()
            raise

def check_state_mounts(paths):
    for line in Path("/proc/self/mountinfo").read_text().splitlines():
        target=line.split()[4]
        if any(target==p or target.startswith(p+"/") for p in paths):
            raise ValueError("state has a separate mount; preserve/migrate it before removal: "+target)

def stop_idle_scope():
    # The transient Slurm v2 step scope outlives slurmd, even on a drained node.
    unit = "slurmstepd.scope"
    if not ok("systemctl", "is-active", "--quiet", unit):
        return
    path = run("systemctl", "show", unit, "-p", "ControlGroup", "--value")
    if path not in ("/user.slice/" + unit, "/system.slice/" + unit):
        raise ValueError("unrecognized step scope: " + path)
    root = ROOT / path[1:]
    if list(root.glob("job_*")):
        raise ValueError("step cgroups remain in " + path)
    pids = [pid for f in root.rglob("cgroup.procs") for pid in f.read_text().split()]
    expected = Path(BIN).parent / "sbin/slurmstepd"
    if len(pids) != 1 or (Path("/proc") / pids[0] / "exe").resolve() != expected or (
            Path("/proc") / pids[0] / "cmdline").read_bytes().split(bytes(1))[1:] != [b"infinity", b""]:
        raise ValueError("expected only the idle step keeper in " + path)
    run("systemctl", "stop", unit)


def stop_and_archive(archive, paths):
    for unit in list(reversed(WEB_UNITS))+["npu-job-hardware.service"]+list(reversed(BACKEND_UNITS)):
        if ok("systemctl","is-active","--quiet",unit): run("systemctl","stop",unit)
    stop_idle_scope()
    archive.mkdir(mode=0o700,parents=True,exist_ok=True)
    names=[p.lstrip("/") for p in paths if Path(p).exists()]
    if names:
        tmp=archive/"state.tar.next"
        run("tar","--acls","--xattrs","--numeric-owner","-cpf",tmp,"-C","/",*names,timeout=900)
        tmp.replace(archive/"state.tar")
    for unit in WEB_UNITS+BACKEND_UNITS:
        if ok("systemctl","is-enabled","--quiet",unit): run("systemctl","disable",unit)

def dump_database(info, archive):
    if info["db"] in sql("SHOW DATABASES").splitlines():
        tmp=archive/"accounting.sql.next"
        with tmp.open("w") as f:
            subprocess.run(["mariadb-dump","--single-transaction","--databases",info["db"]],stdout=f,check=True)
            f.flush(); os.fsync(f.fileno())
        tmp.replace(archive/"accounting.sql")

def remove_resources(info, paths, archive):
    for path,old in info["acls"].items():
        if acl(path)!=old: run("setfacl","--set-file=-",path,stdin=old+"\n")
    db=info["db"]
    if sql("SELECT COUNT(*) FROM mysql.user WHERE user='slurm' AND host='localhost'")!="0":
        for pat in (db,db_pattern(db)):
            if f"ON `{pat}`.*" in sql("SHOW GRANTS FOR 'slurm'@'localhost'"):
                sql(f"REVOKE ALL PRIVILEGES ON `{pat}`.* FROM 'slurm'@'localhost'")
        if info["db_user_new"]:
            grants=sql("SHOW GRANTS FOR 'slurm'@'localhost'").splitlines()
            if all(x.startswith("GRANT USAGE ON *.* TO ") for x in grants):
                sql("DROP USER 'slurm'@'localhost'")
    if db in sql("SHOW DATABASES").splitlines():
        if not (archive/"accounting.sql").stat().st_size: raise ValueError("missing accounting archive")
        sql(f"DROP DATABASE `{db}`")
    for path in paths:
        if Path(path).exists(): shutil.rmtree(path)
    if ok("rpm","-q",RPM_NAME): run("rpm","-e",RPM_NAME)
    if info["user_new"] and present("slurm","user"): run("userdel","slurm")
    for group in info["groups_new"]:
        if present(group,"group") and not grp.getgrnam(group).gr_mem: run("groupdel",group)
