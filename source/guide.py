"""Examples and QoS descriptions shared by command help and the user guides."""
import re

EXAMPLES = {
    "script": "npu-job submit -n 2 -- python ./train.py",
    "interactive": "npu-job submit --interactive",
    "image": 'npu-job submit --image IMAGE -v "$PWD:/work" -w /work -- python ./train.py',
    "cancel": "npu-job cancel JOBID",
    "debug": "npu-job submit --interactive --image IMAGE --keep",
    "queue": "npu-job queue --watch",
    "status": "npu-job status",
    "show": "npu-job show JOBID",
    "connect": "npu-job connect JOBID",
    "priority": "npu-job submit --qos priority -n 2 -- python ./train.py",
}

MEMORY_STOP = "不会自动重新排队。减少并行进程或批量大小后重新提交。"
OUTCOMES = {
    "preempt": ("脚本作业被抢占，还有剩余时间", "自动重新排队，沿用原 JobID。再次获配后在原提交目录执行同一命令。用 npu-job show JOBID 查看历次运行。"),
    "interactive": ("交互作业被收回", "会话结束，需要时重新申请。"),
    "timeout": ("达到运行时限", "作业结束。如需继续，重新提交并调整时限。"),
    "memory": ("主存严重不足，系统终止作业", MEMORY_STOP),
    "finished": ("自行取消或程序正常退出", "作业结束。"),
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
    url = f"http://127.0.0.1:{port}/guide.html"
    if english:
        return f"User guide and job status   Forward {port} via SSH/VS Code, then open {url}"
    return f"使用手册与作业状态　SSH/VS Code 转发 {port} 后打开 {url}"
