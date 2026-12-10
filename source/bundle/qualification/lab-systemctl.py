#!/usr/bin/python3 -EsB
"""Private test service adapter. Runs real daemons in a PID namespace without booting PID 1/systemd."""
import os
from pathlib import Path
import pwd
import signal
import subprocess
import sys
import time
args=sys.argv[1:]
act=args[0]; units=[s.removesuffix(".service") for s in args[1:] if not s.startswith("-")]
run=Path("/run/role-test");run.mkdir(exist_ok=True)
prefix="/opt/npu-job-slurm/25.11.9/sbin/"
site="/usr/local/lib/npu-job-scheduler/"
cmds={"slurmdbd":["setpriv","--reuid=slurm","--regid=slurm","--init-groups",prefix+"slurmdbd","-D"],
      "slurmctld":[prefix+"slurmctld","-D"],"slurmd":[prefix+"slurmd","-D"],
      "npu-job-watchdog":["/usr/bin/python3","-EsB",site+"node.py","watch"],
      "npu-job-scheduler":["/usr/bin/python3","-EsB",site+"service.py"],
      "npu-job-web":["setpriv","--reuid=nobody","--regid=nobody","--init-groups","/usr/bin/python3","-EsB",site+"web/server.py"]}
deps={"munge","mariadb"}
if Path("/sys/fs/cgroup/cpuset/npu-job-dev").is_dir():
    deps.add("npu-job-dev-cpuset")
def alive(unit):
    f=run/(unit+".pid")
    return f.exists() and Path("/proc",f.read_text(),"exe").exists()
def start(unit):
    if unit=="npu-job-hardware":
        subprocess.run(["/usr/bin/python3","-EsB",site+"telemetry.py"],check=True)
    elif unit=="npu-job-hardware.timer":
        (run/(unit+".active")).touch()
    elif unit in cmds and not alive(unit):
        rtdir={"slurmdbd":"/run/slurmdbd","slurmctld":"/run/slurmctld","slurmd":"/run/slurmd","npu-job-scheduler":"/run/npu-job-scheduler"}.get(unit)
        if rtdir:
            Path(rtdir).mkdir(mode=0o755,exist_ok=True)
            if unit in ("slurmctld","slurmdbd"):
                uid=pwd.getpwnam("slurm");os.chown(rtdir,uid.pw_uid,uid.pw_gid)
        with (run/(unit+".log")).open("a") as out:
            p=subprocess.Popen(cmds[unit],stdin=subprocess.DEVNULL,stdout=out,stderr=out,start_new_session=True)
        (run/(unit+".pid")).write_text(str(p.pid))
def stop(unit):
    if alive(unit):
        pid=int((run/(unit+".pid")).read_text());os.kill(pid,signal.SIGTERM)
        for _ in range(30):
            if not alive(unit):break
            time.sleep(.1)
        if alive(unit):
            os.kill(pid,signal.SIGKILL)
            for _ in range(25):
                if not alive(unit):break
                time.sleep(.1)
            if alive(unit):raise RuntimeError(unit+" did not stop after the kill deadline")
    (run/(unit+".active")).unlink(missing_ok=True)
if act=="show":
    name=args[-1];print("loaded" if Path("/etc/systemd/system",name).exists() else "not-found")
elif act=="daemon-reload": pass
elif act in ("is-enabled","is-active"):
    u=units[-1]
    enabled=(run/(u+".enabled")).exists()
    sys.exit(0 if u in deps or (enabled if act=="is-enabled" else alive(u) or (run/(u+".active")).exists()) else 3)
else:
    for u in units:
        if act=="enable":
            (run/(u+".enabled")).touch()
            if "--now" in args:start(u)
        elif act=="disable":(run/(u+".enabled")).unlink(missing_ok=True)
        elif act=="start": start(u)
        elif act=="stop":stop(u)
        elif act=="restart":stop(u);start(u)
        else:raise ValueError(args)
