"""Show the allocated host devices and the application runtime IDs."""
import os
from pathlib import Path
from unified import membership, task_job
from settings import SITE
from adapters.cann import data_device, show_runtime_ids


def devices():
    job = task_job(membership("self"), SITE)
    if job is None:
        raise ValueError("此命令在 Slurm 作业内运行 / run inside a Slurm job")
    native = str(job)
    fields=Path("/var/lib/npu-job-scheduler/grants",native).read_text().split()
    if int(fields[0])!=os.getuid():
        raise ValueError("allocation identity mismatch")
    hosts=[i for i in range(SITE["devices"]) if int(fields[2],16)&(1<<i)]
    current=[]
    for device in hosts:
        try:
            fd=os.open(data_device(device),os.O_RDWR|os.O_CLOEXEC)
        except PermissionError:
            continue
        os.close(fd)
        current.append(device)
    print("Slurm JobID",native,"· 作业 Device / job host IDs",",".join(map(str,hosts)))
    if current!=hosts:print("当前作业步 / step host IDs",",".join(map(str,current)))

    show_runtime_ids(current, SITE)
