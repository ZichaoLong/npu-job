"""Examples shared by command help and the operator-independent user guides."""
import re

EXAMPLES = {
    "script": "npu-job submit -n 2 -- python ./train.py",
    "interactive": "npu-job submit --interactive",
    "queue": "npu-job queue --watch",
    "status": "npu-job status",
    "show": "npu-job show JOBID",
    "connect": "npu-job connect JOBID",
    "priority": "npu-job submit --qos priority -n 2 -- python ./train.py",
}


def expand_examples(text):
    return re.sub(r"\{\{example:(\w+)\}\}", lambda m: EXAMPLES[m[1]], text)


def web_hint(port, english=False):
    url = f"http://127.0.0.1:{port}/#guide"
    if english:
        return f"User guide and job status   Forward {port} via SSH/VS Code, then open {url}"
    return f"使用手册与作业状态　SSH/VS Code 转发 {port} 后打开 {url}"
