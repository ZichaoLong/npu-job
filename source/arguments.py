"""Argument definitions shared by the client, administration and Bash completion."""
import argparse
import re

from guide import EXAMPLES, qos_help
from policy import INTERACTIVE_SECONDS, QOS


def duration(raw):
    match = re.fullmatch(r"(\d+(?:\.\d+)?)([smhd]?)", raw)
    if not match:
        raise argparse.ArgumentTypeError("时长可用 40m、2h、90s、1d")
    value = int(float(match[1]) * {"": 60, "s": 1, "m": 60, "h": 3600, "d": 86400}[match[2]])
    if value <= 0:
        raise argparse.ArgumentTypeError("时长必须大于零")
    return value


FORMAT = argparse.RawDescriptionHelpFormatter
JOBID = "队列中的作业编号，也可填写数组元素编号，例如 123_4"
TIERS = ("3  可选 standard\n"
         "2  可选 standard、priority\n"
         "1  可选 standard、priority、primary-wait、primary-preempt\n"
         "所有账户提交时默认使用 standard。--tier 1 仅限站点 owners 名单中的账户。\n"
         "如需临时授权使用 primary-wait 和 primary-preempt，可用 npu-job admin grant USER，结束后用 revoke 撤回。")


def commands(parser):
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            return action.choices
    return {}


def add(group, name, summary, *, detail=None, examples=()):
    epilog = "示例\n  " + "\n  ".join(examples) if examples else None
    return group.add_parser(name, help=summary, description=detail or summary,
                            epilog=epilog, formatter_class=FORMAT)


def admin_commands(parser):
    group = parser.add_subparsers(dest="action", title="管理命令", metavar="COMMAND", required=True)
    mode = add(group, "access", "查看运行模式，切换直用与调度，或收回中断事务的权限",
               detail="切换前先暂停并排空作业。先用 --dry-run 核对名单和 UID，再用 --confirm TOKEN。切回调度后仍需 resume。")
    mode.add_argument("mode", choices=("direct", "scheduled", "recover"), nargs="?")
    mode.add_argument("--keep-maintenance", metavar="FILE", help="进入直用时核验并保留已有维护门")
    mode.add_argument("--confirm", metavar="TOKEN")
    mode.add_argument("--require-shared", action="store_true", help="要求所有 Device 确认驱动共享，持久生效")
    direct = add(group, "direct", "列出直用授权、授予或收回个人直用权限，保留作业档位和提交开关")
    direct.add_argument("operation", choices=("grant","revoke"), nargs="?")
    direct.add_argument("user", metavar="USER", nargs="?")
    for item in (mode, direct):
        item.add_argument("--dry-run", action="store_true", help="仅预览，不改动权限")
        item.add_argument("--json", action="store_true", help="以 JSON 输出（默认）")
    enroll = add(group, "enroll", "登记系统账户，或修改已登记账户的基础档位",
                 detail="新登记的账户默认关闭提交。重新登记会保留已有的开放状态和临时授权。\n\n" + TIERS,
                 examples=("npu-job admin enroll USER --tier 2", "npu-job admin open USER"))
    enroll.add_argument("user", metavar="USER", help="已存在的开发账户名")
    enroll.add_argument("--tier", type=int, required=True, choices=(1, 2, 3),
                        help="基础档位，决定这个账户可以选用哪些作业 QoS")
    for name, summary, detail in (
        ("open", "允许已登记账户提交新作业", "开放新提交，沿用已登记的档位和授权。首次使用先运行 enroll。"),
        ("close", "关闭该账户的新提交", "关闭新提交。已经提交的作业可继续排队或运行。"),
        ("grant", "临时授权账户使用全部四个 QoS", "允许基础档位为 2 或 3 的账户选择 priority、primary-wait 和 primary-preempt，直到管理员执行 revoke。提交开关由 open、close 管理。"),
        ("revoke", "撤回临时授权，恢复基础档位", "以后排队和重排时按基础档位分配。已由节点接单的本轮作业继续运行。"),
        ("preview", "查看一个账户的授权和活动作业", "输出中 account 的三个值依次是基础档位、是否临时授权、是否开放提交。"),
    ):
        add(group, name, summary, detail=detail).add_argument("user", metavar="USER", help="系统账户名")
    add(group, "accounts", "列出登记账户、提交开关、默认和可选 QoS")
    add(group, "status", "查看调度快照、队列及排空的设备")
    add(group, "device-health", "只读核对调度、租约、共享状态和最近一次驱动采样")
    add(group, "sharing-check", "是否要求新分配确认驱动已开启共享，限暂停分配时设置").add_argument(
        "mode", choices=("on", "off"), help="只设置检查，不改变驱动")
    add(group, "audit", "核对队列、设备分配与实际运行状态")
    report = add(group, "report", "汇总等待时间、抢占恢复、回填和设备用量")
    report.add_argument("--hours", type=int, default=168, metavar="HOURS", help="向前统计的小时数，默认 168")
    report.add_argument("--include-tests", action="store_true", help="统计范围包含历史试运行时段")
    reset = add(group, "reset", "预览归档与归零，保留账户、QoS、设备配置及用户文件",
                detail="默认仅预览。需排空队列，归档原有历史并重置近期公平卡时和编号。维护期间禁止提交。",
                examples=("npu-job admin reset", "npu-job admin reset --apply TOKEN", "npu-job admin reset --archives"))
    operations = reset.add_mutually_exclusive_group()
    operations.add_argument("--apply", metavar="TOKEN", help="按预览凭据执行，现场变化后须重新预览")
    operations.add_argument("--recover", action="store_true", help="在恢复开放前撤销中断的切换，或归档验收作业并恢复原批次")
    operations.add_argument("--archives", action="store_true", help="列出归零归档和当前维护进度")
    operations.add_argument("--check", metavar="ID", help="校验归档完整性并查看离线报表")
    operations.add_argument("--open", action="store_true", help="完成核验后恢复原提交权限")
    reset.add_argument("--hold", action="store_true", help="执行归零并保持禁提，供管理员核验")
    reset.add_argument("--trial", action="store_true", help="与 --apply --hold 同用，仅接受一次性验收票据")
    add(group, "pause", "暂停发放新的设备分配")
    add(group, "resume", "恢复发放新的设备分配")
    for name, summary in (("drain", "停止向指定设备发放新分配"), ("undrain", "允许指定设备重新参与分配")):
        add(group, name, summary).add_argument("ids", metavar="ID[,ID…]", help="宿主逻辑 Device ID，以逗号分隔")
    add(group, "recall", "召回一个运行中的作业，按规则交还设备").add_argument("job", metavar="JOBID", help=JOBID)
    backup = add(group, "backup", "备份调度状态和账本")
    backup.add_argument("folder", metavar="DIR", help="要创建的备份目录")
    backup.add_argument("--keep-maintenance", metavar="FILE", help="冷备时核验并保留已有维护门")
    backup.add_argument("--cold", action="store_true", help="队列排空并暂停调度后，制作可用于完整恢复的冷备份")
    backup.add_argument("--portable", action="store_true", help="为同配置替换机生成离线核对清单，需 --cold")
    restore = add(group, "restore", "从冷备份离线恢复已排空的站点")
    restore.add_argument("--replacement", metavar="SHA256", help="仅在空白替换机验证冷备清单，默认预览")
    restore.add_argument("--target-epoch", help="确认预览返回的目标批次")
    restore.add_argument("--snapshot", metavar="SHA256", help="同批次恢复时核对冷备摘要，默认只预览")
    restore.add_argument("--source-offline", action="store_true", help="确认原控制器已隔离")
    restore.add_argument("--apply", action="store_true", help="确认执行离线恢复，保持暂停和维护门")
    restore.add_argument(
        "folder", metavar="DIR", help="root 所有的私有冷备份目录")


def build_parser():
    parser = argparse.ArgumentParser(prog="npu-job", description="提交 NPU 作业，查看队列和设备分配。",
                                     formatter_class=FORMAT, epilog="常用示例\n  " + "\n  ".join(
                                         EXAMPLES[k] for k in ("script", "interactive", "image", "queue", "connect")))
    group = parser.add_subparsers(dest="action", title="命令", metavar="COMMAND", required=True)
    submit = add(group, "submit", "提交脚本作业或交互作业，--image 使用 Podman 镜像",
                 detail="脚本作业执行 -- 后的命令。交互作业用 --interactive 打开终端。\n\n"
                        "可按账户授权选择作业 QoS\n" + qos_help(),
                 examples=(EXAMPLES["script"],
                           "npu-job submit --interactive --time 30m", EXAMPLES["image"], EXAMPLES["debug"]))
    submit.add_argument("--json", action="store_true", help="脚本作业返回 JSON 提交结果")
    submit.add_argument("--interactive", "--shell", action="store_true",
                        help=f"保持主终端打开。两种 primary 省略 --time 时不限时，其他档最长 {INTERACTIVE_SECONDS // 60} 分钟")
    devices = submit.add_mutually_exclusive_group()
    devices.add_argument("-n", "--npus", type=int, metavar="N", help="申请 N 个逻辑 Device，默认 1 个")
    devices.add_argument("--device-ids", metavar="ID[,ID…]", help="申请指定的一组设备，例如 0,1")
    submit.add_argument("--qos", choices=tuple(QOS), default="standard", help="按账户授权选择作业 QoS，默认 standard")
    submit.add_argument("--time", type=duration, metavar="DURATION", help="累计持卡时限，例如 30m 或 2h。省略单位按分钟")
    submit.add_argument("--no-backfill", action="store_true", help="仅等待正式轮次，放弃提前借用空卡")
    submit.add_argument("--image", metavar="IMAGE", help="用本地 Rootless Podman 镜像，提交时固定 ID，不拉取。先用 podman images 查看")
    submit.add_argument("-v", "--volume", action="append", default=[], metavar="HOST:DEST[:ro|rw]",
                        help="挂载文件或目录，可重复。默认不挂载项目和家目录")
    submit.add_argument("-w", "--workdir", metavar="DIR", help="容器内的绝对工作目录")
    submit.add_argument("--keep", action="store_true", help="交互镜像作业退出后保留容器。用 show 查看 podman commit 保存命令")
    submit.add_argument("command", nargs=argparse.REMAINDER, metavar="COMMAND",
                        help="在 -- 后填写启动命令及参数。脚本作业重排后沿用 JobID 并再次执行这条命令")
    queue = add(group, "queue", "查看所有活动作业及等待原因")
    queue.add_argument("--watch", action="store_true", help="在终端每两秒刷新，按 Ctrl-C 退出")
    status = add(group, "status", "查看硬件占用与作业分配概览")
    show = add(group, "show", "查看作业的运行记录、名次、保障余额和阻塞原因")
    show.add_argument("job", metavar="JOBID", help=JOBID)
    for command in (queue, status, show):
        command.add_argument("--json", action="store_true", help="输出一次 JSON 快照")
    connect = add(group, "connect", "在本人运行中的作业另开终端，可多次连接。退出附加终端不结束作业",
                  examples=(EXAMPLES["connect"], "npu-job connect JOBID -- python -V"))
    connect.add_argument("--node", metavar="NODE", help="选择该作业分配到的节点，写在 JOBID 前")
    connect.add_argument("--host", action="store_true", help="进入获配宿主作业步。默认进入当前作业容器（如有）")
    connect.add_argument("--tty", action="store_true", help="为指定命令分配终端。无命令时默认打开交互终端")
    connect.add_argument("job", metavar="JOBID", help=JOBID)
    connect.add_argument("command", nargs=argparse.REMAINDER, metavar="COMMAND",
                         help="在 -- 后填写要执行的命令。默认无伪终端，适合 SSH 和管道。省略命令时打开交互 Bash")
    for name, summary in (
        ("hold", "暂时挂起本人正在排队或等待恢复的作业"),
        ("resume", "让本人已挂起的作业恢复排队"),
        ("prefer", "指定本人下一份正式保障优先给哪个 standard 或 priority 作业"),
        ("cancel", "取消本人指定的作业"),
    ):
        add(group, name, summary).add_argument("job", metavar="JOBID", help=JOBID)
    for name, summary in (
        ("allocation", "作业内查看本轮授权、作业步和资源，不打开设备"),
        ("devices", "在作业内打开设备，核对宿主和应用所见的设备编号"),
        ("policy", "查看保障时长和排队规则，--json 包含本人准入和可选 QoS"),
    ):
        add(group, name, summary).add_argument("--json", action="store_true", help="输出一次 JSON 快照")
    add(group, "skill", "查看随包 AI Skill 和注册方法",
        detail="公共资料在 /usr/local/share/npu-job/skills/npu-job/SKILL.md。\n"
               "可按客户端要求链接此目录。以下命令在已有个人目录中只创建一个链接，不覆盖同名文件。",
        examples=("ln -sT /usr/local/share/npu-job/skills/npu-job ~/.agents/skills/npu-job",))
    admin = add(group, "admin", "管理账户准入、设备分配和备份",
                detail="enroll 登记基础档位，open 开放新提交。grant 可临时授权账户使用全部四个 QoS。\n"
                       "管理命令在调度后端由 root 执行。所有用户均可查看帮助。",
                examples=("npu-job admin enroll USER --tier 3", "npu-job admin open USER",
                          "npu-job admin accounts"))
    admin_commands(admin)
    add(group, "help", "查看指定命令的帮助").add_argument(
        "topic", nargs="*", metavar="COMMAND", help="例如 submit 或 admin enroll")
    return parser
