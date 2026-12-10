"""Race native interactive submissions under different user QoS on the disposable cluster."""
import json
import os
from pathlib import Path
import subprocess
import time

env = dict(os.environ, HOME="/tmp")
user = ["setpriv", "--reuid=labuser", "--regid=labuser", "--init-groups"]
def observe():
    text = subprocess.check_output(["squeue", "-a", "-h", "-u", "labuser", "-o", "%i"], text=True)
    return text.split()
assert not observe()
subprocess.run(["npu-job","admin","pause"],check=True,stdout=subprocess.DEVNULL)
children = []
try:
    for qos in ("standard","priority","primary-wait","primary-preempt"):
        children.append(subprocess.Popen([*user,"srun","--gres=npu:1","--qos="+qos,"/bin/true"],
                                          env=env,cwd="/tmp",text=True,stdout=subprocess.PIPE,stderr=subprocess.STDOUT))
    for _ in range(80):
        ids = observe()
        if len(ids) == 1 and sum(p.poll() is not None for p in children) == 3:
            break
        time.sleep(.15)
    assert len(ids) == 1 and sum(p.poll() is None for p in children) == 1, (ids,[p.poll() for p in children])
    duplicate=subprocess.run([*user,"npu-job","submit","--interactive","--qos","priority"],env=env,cwd="/tmp",
                             capture_output=True,text=True,timeout=8)
    assert duplicate.returncode and ids[0] in duplicate.stderr, (ids,duplicate.stderr)
    print("INTERACTIVE_CONCURRENT_LIMIT=1",ids[0],flush=True)
finally:
    for key in observe():
        subprocess.run(["scancel",key],check=True)
    subprocess.run(["npu-job","admin","resume"],check=True,stdout=subprocess.DEVNULL)
    for child in children:
        child.communicate(timeout=10)
    for _ in range(60):
        if not observe() and not json.loads(Path("/run/npu-job-scheduler/queue.json").read_text())["jobs"]:
            break
        time.sleep(.2)
