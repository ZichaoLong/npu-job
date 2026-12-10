"""Short SSH and editor terminal hints, read from the installed site only."""
import json
import os
from pathlib import Path

SITE = Path("/etc/npu-job/site.json")
PUBLIC = Path("/var/lib/npu-job-scheduler/public")


def login_hint(english, uid):
    try:
        site = json.loads(SITE.read_text())
        port = int(site["web_port"])
    except (OSError, KeyError, ValueError, TypeError):
        port = 8788
        site = {}
    submit = "npu-job submit -n 2 -- python ./train.py"
    queue = "npu-job queue"
    url = f"http://127.0.0.1:{port}/#guide"
    opened = (PUBLIC / f"open-{uid}").is_file()
    note = ""
    if not opened and not site.get("control_ssh"):
        note = " (submission requires administrator access approval)" if english else "（提交需管理员开放）"
    if english:
        return (f"NPU jobs  {submit}{note}    Queue  {queue}",
                f"User guide  Forward remote port {port} via SSH or VS Code Ports, then open {url}")
    return (f"NPU 作业  {submit}{note}    查看队列  {queue}",
            f"使用手册  用 SSH 或 VS Code「端口」转发远端 {port}，打开 {url}")


if __name__ == "__main__":
    english = os.environ.get("NPU_JOB_LANG") == "en" or os.environ.get("LANG", "").startswith("en")
    print("\n".join(login_hint(english, os.getuid())))
