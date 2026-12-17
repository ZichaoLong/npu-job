"""Examples and QoS descriptions shared by command help and the user guides."""
import re

EXAMPLES = {
    "script": "npu-job submit -n 2 -- python ./train.py",
    "interactive": "npu-job submit --interactive",
    "image": 'npu-job submit --image IMAGE -v "$PWD:/work" -w /work -- python ./train.py',
    "debug": "npu-job submit --interactive --image IMAGE --keep",
    "queue": "npu-job queue --watch",
    "status": "npu-job status",
    "show": "npu-job show JOBID",
    "connect": "npu-job connect JOBID",
    "priority": "npu-job submit --qos priority -n 2 -- python ./train.py",
}

QOS_DESCRIPTIONS = {
    "standard": "所有账户省略 --qos 时的默认选择。同档作业按保障和排队规则轮流用卡。",
    "priority": "需要这组卡时，可以抢占 standard 作业。",
    "primary-wait": "等待所需的整组卡空闲。",
    "primary-preempt": "需要抢占时，先回收 standard 作业的卡，仍缺卡时再考虑 priority 作业。",
}


def qos_help():
    return "\n".join(f"  {name:<16} {description}" for name, description in QOS_DESCRIPTIONS.items())


def expand_examples(text):
    return re.sub(r"\{\{example:(\w+)\}\}", lambda m: EXAMPLES[m[1]], text)


def web_hint(port, english=False):
    url = f"http://127.0.0.1:{port}/index.html#guide"
    if english:
        return f"User guide and job status   Forward {port} via SSH/VS Code, then open {url}"
    return f"使用手册与作业状态　SSH/VS Code 转发 {port} 后打开 {url}"
