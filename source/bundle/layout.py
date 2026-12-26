"""Declared file layout of the standalone and login-client roles."""
import json
from pathlib import Path
import re
from urllib.parse import urlsplit

from settings import validate_site
from unified import parent
from adapters.cann import data_device, device_paths
from policy import INTERACTIVE_SECONDS

from product import VERSION
RPM_NAME = "slurm-npu-job-25.11.9-2.product.aarch64"
RPM_SHA = "6e1f9961cc5cc512494181386266447159c575d871e123529f44492f27684e6c"
LIB = "/usr/local/lib/npu-job-scheduler"
BIN = "/opt/npu-job-slurm/25.11.9/bin"
BASE = "/var/lib/npu-job-scheduler"
STATE = [BASE, "/var/lib/slurm/ctld", "/var/spool/slurmd", "/run/npu-job-scheduler"]
UNIT_DIR = "/etc/systemd/system"
BACKEND_UNITS = ["slurmdbd.service", "npu-job-watchdog.service", "slurmctld.service",
                 "slurmd.service", "npu-job-scheduler.service"]
WEB_UNITS = ["npu-job-web.service","npu-job-hardware.timer"]
CPU_FIELDS = ["CPUs","Boards","SocketsPerBoard","CoresPerSocket","ThreadsPerCore","RealMemory"]
CLIENT = "product allocation guide arguments cli completion containers notice native_jobs devices unified policy settings status_data examples-checkpoint interactive_session".split()
BACKEND = "access admin recovery reset common node reporting service telemetry".split()
COMMANDS = "sacct sacctmgr salloc sbatch scancel scontrol sinfo sprio squeue srun".split()

def profile(data):
    role=data["role"]
    if role not in ("standalone","login") or set(data)-{"role","site","topology"}:
        raise ValueError("role must be standalone or login; fields: role, site, topology")
    for field in ("cluster","node","devices","owners","direct_owners"):
        if field not in data["site"]:
            raise ValueError("profile.site requires "+field)
    site=validate_site(data["site"])
    if role=="login":
        if not site["snapshot_url"] or not site["control_ssh"]:
            raise ValueError("login requires snapshot_url and control_ssh")
        addr=urlsplit(site["snapshot_url"])
        if not addr.hostname or addr.username or addr.password or addr.fragment or addr.query:
            raise ValueError("snapshot_url must be an HTTP(S) base URL without credentials or query")
        if addr.hostname in ("localhost","127.0.0.1","::1",site["web_bind"]) and (addr.port or (443 if addr.scheme=="https" else 80))==site["web_port"]:
            raise ValueError("the upstream URL points to the login web service")
    else:
        if site["control_ssh"] or site["snapshot_url"] or site["client_bin"]!=BIN:
            raise ValueError("standalone requires the bundled native prefix and local snapshots")
        hw=data["topology"]
        if set(hw)!=set(CPU_FIELDS) or any(type(hw[k])!=int or hw[k]<=0 for k in CPU_FIELDS):
            raise ValueError("invalid CPU/RealMemory topology")
        if hw["CPUs"]!=hw["Boards"]*hw["SocketsPerBoard"]*hw["CoresPerSocket"]*hw["ThreadsPerCore"]:
            raise ValueError("CPU dimensions do not multiply to CPUs")
    return site

def objects(src, data, manual):
    site=profile(data)
    files={}
    def file(dest, content, mode=0o644, owner="root"):
        files[dest]=dict(content=content,mode=mode,owner=owner)
    def copy(dest, name, mode=0o644, owner="root"):
        file(dest,(src/name).read_bytes(),mode,owner)
    def link(dest,target):
        files[dest]=dict(link=target)
    fileset=CLIENT + (BACKEND if data["role"]=="standalone" else [])
    for name in fileset:
        copy(LIB+"/"+name+".py",name+".py",0o755 if name in ("admin","node") else 0o644)
    for name in ("__init__.py", "cann.py"):
        copy(LIB + "/adapters/" + name, "adapters/" + name)
    for name in ("index.html","rules.html","web.js","style.css","server.py","pages.py", "resources.py", "portal.js", "monitor.js", "guide.html", "images.html"):
        copy(LIB+"/web/"+name,"web/"+name)
    copy(LIB+"/interactive.bash","interactive.bash")
    copy("/usr/local/bin/npu-job","packaging/npu-job",0o755)
    copy("/etc/bash_completion.d/npu-job","packaging/npu-job-completion")
    for item in ("SKILL.md", "public.json", "references/allocation.md"):
        file("/usr/local/share/npu-job/skills/npu-job/" + item,
             (src.parent/"skills"/"npu-job"/item).read_bytes())
    file("/usr/local/share/npu-job/VERSION", (VERSION+"\n").encode())
    file("/usr/local/share/npu-job.md",manual.read_bytes())
    file("/usr/local/share/npu-job-images.md", (manual.parent/"npu-job-images.md").read_bytes().replace(b"](user.md)",b"](npu-job.md)"))
    file("/etc/npu-job/site.json",(json.dumps(data["site"],ensure_ascii=False,indent=2)+"\n").encode())
    copy(UNIT_DIR+"/npu-job-web.service","packaging/npu-job-web.service")
    if data["role"]=="login":
        return files
    cluster,node,n=site["cluster"],site["node"],site["devices"]
    hw=data["topology"]
    gres=",".join(f"npu:id{i:02}:1" for i in range(n))
    node_line=f"NodeName={node} NodeAddr=127.0.0.1 "+" ".join(f"{k}={hw[k]}" for k in CPU_FIELDS)+f" Gres={gres} State=UNKNOWN"
    plugin = "npu_job_host" if site["resource_pool"] == "host" else "npu_job"
    def render(template, values):
        text = (src / template).read_text()
        fields = set(re.findall(r"@([A-Z_]+)@", text))
        if fields != set(values):
            raise ValueError(f"{template}: unexpected template fields {fields ^ set(values)}")
        for key, value in values.items():
            text = text.replace("@" + key + "@", str(value))
        return text
    conf = render("slurm.conf.in", dict(CLUSTER=cluster, NODE=node, NODE_LINE=node_line, TASK_PLUGIN=plugin))
    file("/etc/slurm/slurm.conf",conf.encode())
    dbd = render("slurmdbd.conf.in", dict(NODE=node, CLUSTER=cluster))
    file("/etc/slurm/slurmdbd.conf",dbd.encode(),0o600,"slurm")
    file("/etc/slurm/gres.conf","".join(f"NodeName={node} Name=npu Type=id{i:02} File={data_device(i)}\n" for i in range(n)).encode())
    lua = render("job_submit.lua.in", dict(CAPACITY=n, INTERACTIVE_SECONDS=INTERACTIVE_SECONDS, CLUSTER=cluster))
    file("/etc/slurm/job_submit.lua",lua.encode())
    file("/etc/slurm/cgroup.conf",render("cgroup.conf", dict(SLICE=parent(site))).encode())
    for unit in BACKEND_UNITS:
        if unit.startswith("slurm"):
            name=unit.removesuffix(".service") if hasattr(str,"removesuffix") else unit[:-8]
            copy(UNIT_DIR+"/"+unit,"packaging/"+unit)
            override = (src / "packaging" / (name + "-override.conf")).read_text()
            if name == "slurmd":
                override = override.replace("@SLICE@", parent(site))
                if site["resource_pool"] == "shared":
                    override += "\n[Unit]\nRequires=npu-job-dev-cpuset.service\nAfter=npu-job-dev-cpuset.service\n"
            file(UNIT_DIR+"/"+unit+".d/70-npu-job.conf", override.encode())
        else:
            copy(UNIT_DIR+"/"+unit,unit)
    for unit in ("npu-job-hardware.service","npu-job-hardware.timer"):
        copy(UNIT_DIR+"/"+unit,"packaging/"+unit)
    copy("/etc/udev/rules.d/99-zzz-npu-job-device.rules","packaging/99-zzz-npu-job-device.rules")
    for cmd in COMMANDS:
        link("/usr/local/bin/"+cmd,BIN+"/"+cmd)
    return files
