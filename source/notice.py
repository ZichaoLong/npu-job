"""Short SSH and editor terminal hints, read from the installed site only."""
import json
import sys
import os
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from guide import EXAMPLES, web_hint

SITE = Path("/etc/npu-job/site.json")
PUBLIC = Path("/var/lib/npu-job-scheduler/public")


def login_hint(english, uid):
    try:
        site = json.loads(SITE.read_text())
        port = int(site["web_port"])
    except (OSError, KeyError, ValueError, TypeError):
        port = 8788
        site = {}
    submit = EXAMPLES["script"]
    queue = "npu-job queue"
    opened = (PUBLIC / f"open-{uid}").is_file()
    note = ""
    if not opened and not site.get("control_ssh"):
        note = " (submission requires administrator access approval)" if english else "（提交需管理员开放）"
    if english:
        return (f"NPU jobs  {submit}{note}    Queue  {queue}",
                web_hint(port, True))
    return (f"NPU 作业  {submit}{note}    查看队列  {queue}",
            web_hint(port))


if __name__ == "__main__":
    english = os.environ.get("NPU_JOB_LANG") == "en" or os.environ.get("LANG", "").startswith("en")
    print("\n".join(login_hint(english, os.getuid())))
