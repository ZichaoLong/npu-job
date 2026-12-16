"""Run a real allocated job in the isolated HCE lab and inspect its kernel cgroups."""
import errno
import grp
import json
import os
import re
from pathlib import Path
import subprocess
import sys
import time

result = Path("/tmp/qualification-resource-placement.json")


def inside_job():
    paths = {}
    for entry in Path("/proc/self/cgroup").read_text().splitlines():
        _, names, path = entry.split(":", 2)
        paths.update((name, path) for name in names.split(","))
    accesses = []
    site = json.loads(Path("/etc/npu-job/site.json").read_text())
    for device in range(site["devices"]):
        try:
            with open(f"/dev/davinci{device}", "rb", buffering=0) as f:
                accesses.append(0 if f.read(1) == bytes([0]) else -1)
        except OSError as error:
            accesses.append(error.errno)
    result.write_text(json.dumps(dict(paths=paths, access=accesses, groups=os.getgroups(), cpus=sorted(os.sched_getaffinity(0)))))


def verify():
    site = json.loads(Path("/etc/npu-job/site.json").read_text())
    mode = site.get("resource_pool", "host")
    user = ["setpriv", "--reuid=labuser", "--regid=labuser", "--init-groups"]
    group = grp.getgrnam("npu-job-device").gr_gid
    assert group not in map(int, subprocess.check_output([*user, "id", "-G"], text=True).split())
    highest = site["devices"] - 1
    # Only the highest ordinal has a working data device in this fixture.
    result.unlink(missing_ok=True)
    command = f"/usr/bin/python3 -B {Path(__file__).resolve()} job"
    subprocess.run([*user, "sbatch", "--parsable", f"--gres=npu:id{highest:02}:1", "--wrap", command],
                   cwd="/tmp", check=True, stdout=subprocess.DEVNULL)
    for _ in range(160):
        if result.exists():
            break
        time.sleep(.25)
    row = json.loads(result.read_text())
    assert group in row["groups"], row
    assert row["access"] == [errno.EPERM] * highest + [0], row
    paths = row["paths"]
    base = "user.slice" if mode == "shared" else "system.slice"
    assert list(paths) == [""] and re.fullmatch(
        "/" + re.escape(base) + r"/slurmstepd\.scope/job_\d+/step_batch/user/task_0", paths[""]), row
    if mode == "shared":
        actual = Path("/sys/fs/cgroup/user.slice/cpuset.cpus.effective").read_text().strip()
        assert actual and 0 not in row["cpus"], row
    print("RESOURCE_PLACEMENT", mode, row, flush=True)
    for _ in range(100):
        if not json.loads(Path("/run/npu-job-scheduler/queue.json").read_text())["jobs"]:
            return
        time.sleep(.2)
    raise RuntimeError("test job did not release its allocation")


if __name__ == "__main__":
    if sys.argv[1:] == ["job"]:
        inside_job()
    else:
        verify()
