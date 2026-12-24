"""Read-only check for the no-driver synthetic inventory of live-role.sh."""
import json
import os
from pathlib import Path
import subprocess
import sys
import time

if sys.argv[1:] not in (["on"], ["off"]):
    raise SystemExit("use on or off")
enabled = sys.argv[1] == "on"
expected = list(range(int(os.environ["NPU_TEST_DEVICES"]))) if enabled else []
end = time.monotonic() + 40
while True:
    state = json.loads(Path("/run/npu-job-scheduler/queue.json").read_text())
    if state["frozen"] and state["offline"] == expected and sorted(map(int,state["sharing_blocks"])) == expected:
        break
    if time.monotonic() > end:
        raise RuntimeError(state)
    time.sleep(.2)
health = json.loads(subprocess.check_output(["npu-job","admin","device-health"],timeout=20))
assert health["require_shared"] is enabled and health["probed"] is False
assert [r["id"] for r in health["devices"] if r["sharing_blocked"]] == expected
assert all(d["usable"] is None and d["uda"]["state"] == "unknown" for d in health["devices"])
print("SHARING_CHECK_RESULT=0", sys.argv[1], len(expected))
