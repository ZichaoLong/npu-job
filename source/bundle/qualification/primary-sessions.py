"""Interactive budgets and concurrent steps. Disposable HCE synthetic cluster only."""
import json
import os
from pathlib import Path
import pty
import socket
import subprocess
import time

queue = Path("/run/npu-job-scheduler/queue.json")
if (os.geteuid() or socket.gethostname() != "npu-lab01" or
        "npu_lab=1" not in Path("/proc/cmdline").read_text().split() or
        not Path("/run/role-test").is_dir() or json.loads(queue.read_text())["cluster"] != "npu_lab"):
    raise SystemExit("use live-role.sh in a disposable qualification machine")

user = ["setpriv", "--reuid=labuser", "--regid=labuser", "--init-groups", "npu-job"]
options = dict(env=dict(os.environ, HOME="/tmp", TERM="xterm"), cwd="/tmp")


def jobs():
    return json.loads(queue.read_text())["jobs"]


def wait(fn, label, timeout=60):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = fn()
        if result:
            return result
        time.sleep(.25)
    raise RuntimeError((label, jobs()))


def test(qos, duration, hard, overlap=False):
    wait(lambda: not jobs(), "empty queue")
    master, slave = pty.openpty()
    child = subprocess.Popen([*user, "submit", "--interactive", "--device-ids", "1", "--qos", qos, *duration],
                             stdin=slave, stdout=slave, stderr=slave, **options)
    os.close(slave)
    steps = []
    try:
        def ready():
            if child.poll() is not None:
                raise RuntimeError(os.read(master, 8192))
            return next((j for j in jobs() if j["interactive"] and j["terminal_ready"] >= 0), None)
        j = wait(ready, "prompt")
        key = j["key"]
        assert j["qos"] == qos and j["hard"] == hard and j["mask"] == 2, j
        assert (j["budget"] is None) == (hard == -1)
        native = subprocess.check_output(["scontrol", "-o", "show", "job", key], text=True)
        assert ("TimeLimit=UNLIMITED" in native) == (hard == -1), native
        if overlap:
            for _ in range(2):
                steps.append(subprocess.Popen([*user, "connect", key, "--host", "--", "/bin/sh", "-ec",
                                               "npu-job allocation --json; sleep 6"], stdout=subprocess.PIPE,
                                              stderr=subprocess.PIPE, text=True, **options))
            seen = set()
            for step in steps:
                data, errors = step.communicate(timeout=50)
                assert step.returncode == 0, (data,errors)
                view = json.loads(data)
                alloc = view["allocation"]
                assert alloc["host_devices"] == [1] and alloc["generation"] == j["active_generation"]
                assert alloc["attempt"] == j["attempt"] and view["time"]["limit_kind"] == "unlimited"
                assert not view["runtime"]["probed"]
                seen.add(view["step"]["id"])
            assert len(seen) == 2 and child.poll() is None
            again = subprocess.check_output([*user, "connect", key, "--", "npu-job", "allocation", "--json"],
                                            text=True, timeout=35, **options)
            assert json.loads(again)["allocation"] == alloc
        os.write(master, b"exit\n")
        assert child.wait(timeout=45) == 0
        wait(lambda: not jobs(), "main terminal released")
        print("INTERACTIVE_TIME_RESULT=0", qos, hard, key, "overlap", overlap, flush=True)
    finally:
        os.close(master)
        if child.poll() is None:
            child.terminate()
            child.wait(timeout=30)
        for step in steps:
            if step.poll() is None:
                step.terminate()
                step.wait(timeout=30)


for qos, duration, hard in (("primary-wait", [], -1), ("primary-preempt", [], -1),
                            ("primary-preempt", ["--time", "2h"],7200),
                            ("standard", [], 3600), ("priority", ["--time","20m"],1200)):
    test(qos, duration, hard, overlap=qos=="primary-wait")
