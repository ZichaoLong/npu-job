"""Publish aggregate hardware data independently of dispatch and deadlines."""
from collections import Counter
import os
from pathlib import Path
import subprocess
import time
import json
from common import RUN, publish
from settings import SITE
from adapters.cann import parse_devices

def read_int(name):
    try:
        return int(Path(name).read_text())
    except (ValueError,OSError):
        return None

def sample():
    memory={}
    for line in Path("/proc/meminfo").read_text().splitlines():
        field, value=line.split(":",1)
        if field in ("MemTotal","MemAvailable"):
            memory[field]=int(value.split()[0])*1024
    result=dict(at=time.time(),available=False,devices=[],cpu_total=os.cpu_count(),
                load_1m=os.getloadavg()[0],memory=memory,
                pool_limit_bytes=None, pool_used_bytes=None)
    if SITE["resource_pool"] == "shared":
        result["pool_limit_bytes"] = read_int("/sys/fs/cgroup/memory/user.slice/memory.limit_in_bytes")
        result["pool_used_bytes"] = read_int("/sys/fs/cgroup/memory/user.slice/memory.usage_in_bytes")
    try:
        env=dict(os.environ,LC_ALL="C",LANG="C")
        out=subprocess.run([SITE["npu_smi"],"info"],capture_output=True,timeout=10,check=True,text=True,env=env)
        devices,contexts=parse_devices(out.stdout)
        if set(devices)!=set(range(SITE["devices"])):
            raise ValueError("Unexpected device inventory")
        counts=Counter(device for _,device in contexts)
        result["devices"]=[dict(id=i,core=d["core"],hbm_mib=d["hbm"],processes=counts[i]) for i,d in sorted(devices.items())]
        result["available"]=True
    except (OSError,subprocess.SubprocessError,ValueError) as err:
        result["error"]=type(err).__name__
    publish(RUN/"hardware.json",json.dumps(result))
if __name__=="__main__":
    sample()
