"""Verify grouped and split array records in the disposable standalone cluster."""
import json
from pathlib import Path
import subprocess
import time

snapshot = Path("/run/npu-job-scheduler/queue.json")
user = ["setpriv", "--reuid=labuser", "--regid=labuser", "--init-groups"]
def run(*args):
    return subprocess.check_output(args, cwd="/tmp", text=True, timeout=15).strip()


run("npu-job", "admin", "pause")
job = None
try:
    command = 'sleep 2\nprintf "%s\\n" "$SLURM_ARRAY_TASK_ID" > "/tmp/array-$SLURM_ARRAY_JOB_ID-$SLURM_ARRAY_TASK_ID.ok"'
    job = run(*user, "sbatch", "--parsable", "--gres=npu:1", "--array=0-4:2%1", "--wrap", command)
    keys = {f"{job}_{task}" for task in (0, 2, 4)}
    for _ in range(60):
        jobs = json.loads(snapshot.read_text())["jobs"]
        if {j["key"] for j in jobs} == keys and all(j["state"] == "pending" for j in jobs):
            break
        time.sleep(.2)
    else:
        raise AssertionError(("held array import", jobs))
    run("npu-job", "admin", "resume")
    peak = 0
    # Three serial prologs and epilogs can take over 42 seconds under TCG.
    # Bound total wait, keep sampling concurrency and require all output files.
    deadline=time.monotonic()+120
    while time.monotonic()<deadline:
        jobs = json.loads(snapshot.read_text())["jobs"]
        active = sum(j["state"] in ("starting", "running", "saving", "ending") for j in jobs)
        peak = max(peak, active)
        if not jobs:
            break
        time.sleep(.2)
    assert not jobs and peak == 1, (peak, jobs)
    assert all(Path(f"/tmp/array-{job}-{t}.ok").read_text().strip() == str(t) for t in (0, 2, 4))
    print("MULTILINE_ARRAY_RESULT=0 elements=0,2,4 simultaneous=1", flush=True)
finally:
    if job is not None and run("squeue", "-h", "-j", job):
        subprocess.run(["scancel", job], check=True)
    run("npu-job", "admin", "resume")
