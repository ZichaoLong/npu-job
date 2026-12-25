#!/usr/bin/python3
"""Public, unprivileged NPU job interface."""
import json
import itertools
import os
import pwd
from pathlib import Path
import re
import shlex
import socket
import subprocess
import sys
import time

from settings import SITE, read_site, current_epoch
if os.environ.get("NPU_JOB_CLIENT_CONFIG"):
    profile_path=Path(os.environ["NPU_JOB_CLIENT_CONFIG"]).resolve(strict=True)
    SITE.update(read_site(profile_path))

from product import VERSION
from native_jobs import rows
from guide import MEMORY_STOP, qos_help, web_hint
from arguments import build_parser, commands
from policy import QOS, interactive_limit, public_rules
import interactive_session
import containers
from status_data import read_queue, read_status

BIN=Path(SITE["client_bin"])


def device_list(mask):
    return ",".join(str(i) for i in range(SITE["devices"]) if mask & (1<<i))


def snapshot():
    return read_queue()


def preference_text(job):
    # A running backend or a restored snapshot may still use the earlier label.
    return job["preference_reason"].replace("，脚本 ", "，脚本作业 ", 1)


def requeue_label(job):
    n = job.get("requeues", 0)
    return f" · 重排 {n} 次" if n else ""


def owner_history(key, epoch):
    runs = []
    while True:
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as control:
                control.settimeout(3)
                control.connect("/run/npu-job-scheduler/control.sock")
                control.sendall(f"history/{len(runs)} {key}".encode())
                info = json.loads(control.recv(65536))
        except (OSError, ValueError):
            return {}
        if not info or info.get("epoch") != epoch:
            return {}
        runs.extend(info["runs"])
        if len(runs) >= info["total"] or not info["runs"]:
            return dict(info, runs=runs)


def print_runs(job):
    def when(at):
        return time.strftime("%m-%d %H:%M:%S", time.localtime(at)) if at else "至今"
    if job.get("submitted"):
        print("提交时间", when(job["submitted"]), "· 重排", job.get("requeues", 0), "次")
    if not job.get("runs"):
        return
    print("运行记录")
    for run in job["runs"]:
        print(f'  第 {run["number"]} 次  {when(run["start"])} — {when(run["end"])}'
              f'  Device {device_list(run["mask"])}  {run["reason"]}')


def show_queue(args):
    while True:
        view=snapshot()
        if args.json:
            print(json.dumps(view,ensure_ascii=False,indent=2))
            return
        if args.watch and sys.stdout.isatty():
            print("\033[H\033[2J",end="")
        print(time.strftime("%F %T",time.localtime(view["at"])),
              "数据已过期" if time.time()-view["at"]>8 else "",
              "新分配已暂停" if view["frozen"] else f'{view.get("device_count", SITE["devices"])} NPU', "排空",view["offline"] or "—",view.get("pause_reason",""))
        print(f"{'JobID':>9}  {'User':14} {'QoS':15} {'Type':11} {'State':12} {'Device':20} {'保障':>7}  等待原因")
        for j in view["jobs"]:
            target=device_list(j["mask"] or j["fixed"]) or f'任意 {j["n"]}'
            kind = "interactive" if j["interactive"] else "script"
            state=j.get("allocation_state",j["state"])
            rem=("至交还" if j["tier"]==1 else f'{j["remaining"]/60:.1f}m') if j["award"]>=0 else "—"
            if j.get("current_guarantee"):
                rem = "当前保障 " + rem
            if j.get("prefer_next"):
                rem = (rem + " · " if rem != "—" else "") + "下轮首选"
            note = (preference_text(j) if j["interactive"] else
                    f'交互让位 {j["deferrals"]}/{view["rules"]["deferrals"]}' if j["deferrals"] else "")
            state += requeue_label(j)
            print(f'{j["key"]:>9}  {j["user"]:14} {j["qos"]:15} {kind:11} {state:12} {target:20} {rem:>7}  {j["reason"]} {note} {("· "+j.get("lane","")+" #"+str(j["rank"])) if j.get("rank") else ""}')
        if not view["jobs"]:
            print("当前无调度作业 / no scheduled jobs")
        if not args.watch or not sys.stdout.isatty():
            break
        try:
            time.sleep(2)
        except KeyboardInterrupt:
            break


def enter_job(args, parser):
    if not re.fullmatch(r"\d+(?:_\d+)?",args.job):
        parser.error("Use a JobID or array element")
    result=subprocess.run([BIN/"scontrol","--json","show","job",args.job],capture_output=True,text=True,timeout=10)
    if result.returncode:
        parser.error("Select one of your running jobs (JobID unavailable to this user)")
    jobs = rows(result.stdout)
    # Slurm's JSON result for an array element can include its siblings.
    job = jobs.get(args.job)
    if job is None and len(jobs) == 1:
        row = next(iter(jobs.values()))
        if args.job == str(row["JobId"]):
            job = row
    if job is None:
        parser.error("Select a single running job or array element")
    if job["JobState"] != "RUNNING" or job["UserId"] != os.getuid():
        parser.error("Select one of your running jobs")
    native = str(job["JobId"])
    nodes=subprocess.check_output([BIN/"scontrol","show","hostnames",job["NodeList"]],text=True).splitlines()
    node=args.node or (nodes[0] if len(nodes)==1 else None)
    if node not in nodes:
        parser.error("Select --node from this job's allocated nodes")
    command=args.command[1:] if args.command[:1]==["--"] else args.command
    tty = args.tty or not command
    opts=["srun","--jobid="+native,"--overlap","--nodes=1","--ntasks=1","--nodelist="+node]
    if tty:
        opts.append("--pty")
    command = command or ["/bin/bash", "-i"]
    if not args.host and containers.lookup(native):
        command = containers.wrapper("exec", native, "tty" if tty else "pipe", *command)
    os.execv(BIN/"srun",[*opts,*command])

def gateway(args, argv):
    user = pwd.getpwuid(os.getuid()).pw_name
    remote = "exec " + shlex.join(["/usr/local/bin/npu-job", *argv])
    if args.action == "submit":
        remote = "cd -- " + shlex.quote(os.getcwd()) + " && " + remote
    terminal = "-tt" if (args.action == "connect" and (args.tty or not args.command)) or (args.action == "submit" and args.interactive) else "-T"
    command = ["ssh", terminal, "-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
               "-l", user, SITE["control_ssh"], remote]
    if getattr(args, "json", False):
        # Even a failed SSH connection must have a parseable command result.
        result = subprocess.run(command, stdout=subprocess.PIPE)
        try:
            answer = json.loads(result.stdout)
        except ValueError:
            failure("gateway_unconfirmed", "check the remote queue before retrying")
        print(json.dumps(answer, ensure_ascii=False))
        raise SystemExit(1 if result.returncode else 0)
    os.execvp("ssh", command)


def main():
    parser = build_parser()
    argv = sys.argv[1:]
    if argv == ["--version"]:
        print("npu-job", VERSION)
        return
    if argv[:1] == ["_complete"]:
        from completion import candidates
        for item in candidates(parser, argv[1:]):
            print(item)
        return
    if argv in ([], ["help"], ["--help"], ["-h"]):
        english = os.environ.get("NPU_JOB_LANG") == "en"
        parser.print_help()
        print("\n" + web_hint(SITE["web_port"], english))
        return
    if argv == ["admin"]:
        argv = [*argv, "--help"]
    if argv[:1] == ["shell"]:
        argv = ["submit", "--interactive", *argv[1:]]
    if argv[:1] == ["connect"]:
        # argparse.REMAINDER consumes everything after JobID. Also accept
        # connect JOBID --host/--tty, without rewriting anything after --.
        prefix = []
        while len(argv) > 2 and argv[1].split("_")[0].isdigit() and argv[2] in ("--host", "--tty"):
            prefix.append(argv.pop(2))
        argv[1:1] = prefix
    args = parser.parse_args(argv)
    if argv[0] == "help":
        for name in args.topic:
            child = commands(parser).get(name)
            if child is None:
                parser.error("未知的帮助主题 " + name)
            parser = child
        parser.print_help()
        return
    if argv[0] == "admin":
        if os.geteuid() != 0:
            parser.error("管理操作需要 root 权限")
        program = Path(__file__).with_name("admin.py")
        if not program.is_file():
            parser.error("请在本站调度后端运行管理命令")
        os.execv(sys.executable, [sys.executable, "-EsB", str(program), *argv[1:]])
    if args.action == "skill":
        commands(parser)["skill"].print_help()
        return
    if args.action == "submit" and args.json and args.interactive:
        parser.error("--json 仅用于脚本提交")
    if SITE["control_ssh"] and (args.action in ("submit","connect","show","hold","resume","prefer","cancel")
                                or (args.action == "policy" and args.json)):
        gateway(args, argv)
    if args.action=="connect":
        enter_job(args,parser)
    if args.action=="status":
        data=read_status()
        if args.json:
            print(json.dumps(data,ensure_ascii=False,indent=2))
        else:
            q=data["queue"]
            reserved=sum(bin(j["mask"]).count("1") for j in q["jobs"] if j["state"]=="starting")
            assigned=sum(bin(j["mask"]).count("1") for j in q["jobs"] if j["state"]!="starting")
            print(f'{q.get("cluster",SITE["cluster"])} · {q.get("node",SITE["node"])} · 已持卡 {assigned}/{q.get("device_count",SITE["devices"])} NPU · 启动预留 {reserved} · 作业 {len(q["jobs"])}')
            print("调度快照", "过期" if data["queue_stale"] else "在线", "· 硬件采样", "不可用或过期" if data["hardware_stale"] else "在线")
            if q.get("sharing_blocks"):
                print("共享状态未确认，暂停新分配 · Device", ",".join(map(str, q["sharing_blocks"])))
            if not data["hardware_stale"]:
                for device in data["hardware"]["devices"]:
                    hbm=device["hbm_mib"]
                    print(f'Device {device["id"]:>2} · AICore {device["core"] if device["core"] is not None else "—"}% · HBM {str(round(hbm[0]/1024,1))+" GiB" if hbm else "—"} · 驱动进程 {device["processes"]}')
        return
    if args.action=="queue":
        show_queue(args)
        return
    if args.action == "allocation":
        from allocation import allocation, display
        view = allocation()
        if args.json:
            print(json.dumps(view))
        else:
            display(view)
        return
    if args.action=="devices":
        import runpy
        runpy.run_path(str(Path(__file__).with_name("devices.py")))["devices"](args.json)
        return
    if args.action == "policy" and args.json:
        view = snapshot()
        access = dict(submission="unknown", default_qos="standard", allowed_qos=None)
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as control:
                control.settimeout(2)
                control.connect("/run/npu-job-scheduler/control.sock")
                control.sendall(b"access self")
                answer = json.loads(control.recv(1024))
                if isinstance(answer, dict) and "submission" in answer:
                    access.update(answer)
        except (OSError, ValueError):
            pass
        access.setdefault("direct_device_access", "unknown")
        access.setdefault("access_mode", view.get("access_mode", "unknown"))
        print(json.dumps(dict(schema=1, software_version=VERSION, policy_version=view["version"],
                              access=access, rules=view["rules"], at=view["at"], frozen=view["frozen"],
                              stale=not 0 <= time.time()-view["at"] <= 8)))
        return
    if args.action=="policy":
        print("作业 QoS（Quality of Service）")
        print(qos_help())
        view=snapshot()
        rules={**public_rules(),**view.get("rules",{})}
        if view.get("access_mode") in ("direct","blocked"):
            print("当前为直用模式，暂停作业提交" if view["access_mode"]=="direct" else "设备权限待核验，暂停作业提交")
        print("当前策略 / policy version",view["version"])
        table=[]
        for seconds,group in itertools.groupby(enumerate(rules["guarantees"],1),key=lambda x:x[1]):
            numbers=[i for i,_ in group]
            label=str(numbers[0]) if len(numbers)==1 else f"{numbers[0]}–{numbers[-1]}"
            duration_text=f"{seconds//3600}h" if seconds%3600==0 else f"{seconds//60}m"
            table.append(f"{label} Device {duration_text}")
        print("standard 和 priority 各自的每轮同档保障", " · ".join(table))
        if rules.get("guarantees_per_user") == 1:
            print("每个账户的 standard 和 priority 作业合计最多有一份享受正式保障，其余作业可临时借卡。npu-job prefer JOBID 可指定下次优先保障哪份作业。")
        print("primary-wait 和 primary-preempt 脚本作业省略 --time 时可以不限时运行。")
        print(f'普通队排队分 {rules["formula"]} · 近期卡时 U 的半衰期为 {rules["half_life"]} 小时')
        limits = view.get("rules", {}).get("interactive_seconds_by_qos", {})
        primary = [q for q in QOS if limits.get(q, 0) is None]
        cap = f'最长 {rules["interactive_seconds"]/60:g} 分钟'
        if primary:
            cap = "、".join(primary) + " 省略 --time 时不限时，其他档" + cap
        print(f'各档交互作业争取 {rules["terminal_target"]/60:g} 分钟内启动，{cap}，每人 {rules["interactive_limit"]} 份。每份脚本作业全程最多让位 {rules["deferrals"]} 次，同一用户滚动 {rules["deferral_window"]/3600:g} 小时最多 {rules["user_deferrals"]} 次。')
        print(f'每人最多 {rules["unfinished"]} 份未结束作业，同时最多运行 {rules["running"]} 份，最多 {rules["aging"]} 份累计有效等待时间。')
        print(f'收到抢占通知后，保存退出的宽限最长为 {rules["grace"]} 秒。')
        return
    if args.action in ("show","cancel","hold","resume","prefer"):
        if not re.fullmatch(r"\d+(?:_\d+)?",args.job):
            parser.error("invalid JobID")
        if args.action!="show":
            if args.action=="cancel" and not any(x["key"]==args.job for x in snapshot()["jobs"]):
                os.execv(BIN/"scancel",["scancel",args.job])
            with socket.socket(socket.AF_UNIX,socket.SOCK_SEQPACKET) as control:
                control.settimeout(8)
                control.connect("/run/npu-job-scheduler/control.sock")
                control.sendall(f"{args.action} {args.job}".encode())
                reply=control.recv(512).decode()
                if reply != "OK" and not reply.startswith("OK "): raise ValueError(reply)
                print(reply[3:] if reply.startswith("OK ") else reply)
            return
        view=snapshot()
        j=next((x for x in view["jobs"] if x["key"]==args.job),None)
        history = owner_history(args.job, view.get("epoch", "initial")) if not j or j.get("total",0)>20 else {}
        if j and history:
            j.update(runs=history["runs"])
        container = containers.lookup(args.job) if not j or j["uid"] == os.getuid() else None
        if j and container and "attempt" in container and (
                j.get("attempt")!=container["attempt"] or j.get("restarts")!=container.get("generation")):
            container={k:container[k] for k in ("job","image","image_id","interactive","keep")}
        if not j:
            try:
                with socket.socket(socket.AF_UNIX,socket.SOCK_SEQPACKET) as control:
                    control.settimeout(3)
                    control.connect("/run/npu-job-scheduler/control.sock")
                    control.sendall(f"memory-info {args.job}".encode())
                    reason=json.loads(control.recv(1024))
            except (OSError,ValueError):
                reason={}
            if reason:
                if args.json:
                    print(json.dumps(dict(history,key=args.job,state="archived",container=container,
                                          reason="memory_pressure",memory=reason),indent=2))
                    return
                print(f'共享主存不足，作业已终止 · 占用约 {reason["used_mib"]} MiB · 保障 {reason["base_mib"]} MiB',flush=True)
                print(MEMORY_STOP, flush=True)
        if not j and history and args.json:
            print(json.dumps(dict(history,key=args.job,state="archived",container=container),ensure_ascii=False,indent=2))
            return
        if container and args.json:
            print(json.dumps({**(j or {"key": args.job, "state": "archived"}), "container": container},
                             ensure_ascii=False, indent=2))
            return
        if container:
            containers.describe(container)
            sys.stdout.flush()
        if not j and args.json:
            failure("not_found", "没有可用的作业记录 / no visible job record")
        if not j:
            print_runs(history)
            sys.stdout.flush()
            os.execv(BIN/"sacct",["sacct","-j",args.job,"-X","-o","JobID,User,State,Elapsed,AllocTRES"])
        rules=view.get("rules") or public_rules()
        if args.json:
            print(json.dumps(j,ensure_ascii=False,indent=2))
            return
        def interval(seconds):
            if seconds is None or seconds<0:return "不限 / unlimited"
            if seconds<60:return f"{seconds:.0f}s"
            return f"{seconds/60:.1f}m" if seconds<3600 else f"{seconds/3600:.2f}h"
        print(f'Job {j["key"]} · {j["user"]} · QoS {j["qos"]} · {j.get("allocation_state",j["state"])}')
        print_runs(j)
        print("类型 / kind", "交互 / interactive" if j["interactive"] else "脚本作业 / script",
              "· 默认回填 / backfill", "on" if j["backfill"] else "off")
        print("申请 / request",device_list(j["fixed"]) if j["fixed"] else f'任意 {j["n"]}',
              "· 启动预留" if j["state"]=="starting" else "· 当前 Device",device_list(j["mask"]) or "—","· 上次 Device",device_list(j["previous"]) or "—")
        if j.get("rank"):
            print(f'同档 {j["lane"]}队 #{j["rank"]} · {j["age_reason"]}')
        print(f'排队分 {j["S"]:.3f} · W {j["W"]:.3f}h · U {j["U"]:.3f} 卡时 · C {j["C"]}')
        print("本轮保障剩余", "至交还" if j["tier"]==1 and j["award"]>=0 else interval(j["remaining"]) if j["award"]>=0 else "尚未授予",
              "· 已持卡",interval(j["held"]),"· 用户时限剩余",interval(j.get("budget")))
        print(f'临时借用 {"是" if j["loan"] else "否"} · 本轮保障外 {j["borrowed"]:.3f} 卡时 · 本轮中断 {j["cuts"]} 次')
        if not j["interactive"]:
            print(f'已为同档交互让位 {j["deferrals"]}/{rules["deferrals"]} 次 · 队龄 {j["age_reason"]}')
        elif j["preference_reason"]:
            print("交互优先", preference_text(j))
        if j["reason"]:print("原因 / reason",j["reason"])
        for source in j.get("loan_windows",[]):
            when=source.get("window")
            print("借用前序 Job",source["job"],"· Device",",".join(map(str,source["devices"])),
                  "· 预计窗口",time.strftime("%F %T",time.localtime(when)) if when is not None else "待前序整组可用")
        if j.get("prior_jobs"): print("先分配的作业",", ".join(j["prior_jobs"]))
        if j.get("handoff"): print("已保留运行名额，等待接卡",",".join(map(str,j["handoff"])))
        for v in j.get("blockers",[]):
            print("  Device",",".join(map(str,v["devices"])),"· Job",v["job"],"·",v.get("condition",v["state"]))
        if j.get("earliest_if_unchanged"):
            print("按当前分配估计的最早设备窗口",time.strftime("%F %T",time.localtime(j["earliest_if_unchanged"])))
        if j["mask"]: print("受抢后",j.get("next_queue","—"))
        if j["deadline"]>=0: print("保存截止",time.strftime("%F %T",time.localtime(j["deadline"])))
        print("策略版本",view["version"])
        counts=j.get("user_counts")
        if counts:
            if "current_guarantee" in counts:
                print("本人当前保障",counts["current_guarantee"] or "无","· 下轮首选",counts["next_preference"] or "无")
            print(f'用户 {j["user"]} 未结束 {counts["unfinished"]}/{rules["unfinished"]}，并发上限 {rules["running"]}（持卡 {counts["held"]}，启动预留 {counts["starting"]}，交接预留 {counts["handoff"]}），普通计时 {counts["aging"]}/{rules["aging"]}')
        if j.get("retry_at",-1)>view["at"]:
            print("下次启动复查",time.strftime("%T",time.localtime(j["retry_at"])))
        print(f'{rules["formula"]}，近期用量半衰期 {rules["half_life"]}h')
        return
    try:
        dev=list(map(int,args.device_ids.split(","))) if args.device_ids else []
    except ValueError:
        parser.error("invalid device IDs")
    if dev and (min(dev)<0 or max(dev)>=SITE["devices"] or len(dev)!=len(set(dev))):
        parser.error("Device IDs must be unique and in the configured range")
    n=len(dev) or (1 if args.npus is None else args.npus)
    if not 1<=n<=SITE["devices"]:
        parser.error("request a supported number of logical devices")
    interactive = args.interactive
    q = args.qos
    limit = interactive_limit(QOS[q][0])
    if interactive and limit is not None and (args.time or 0)>limit:
        parser.error(f"{q} 交互硬时限为 {limit//60}m")
    ticket=os.environ.pop("NPU_JOB_TEST_TICKET","-")
    gres=",".join(f"npu:id{i:02}:1" for i in sorted(dev)) if dev else f"npu:{n}"
    opts=[f"--gres={gres}",f"--comment=as1:{ticket}:{int(not args.no_backfill)},{args.time or -1},{'i' if interactive else 'b'}"]
    opts.append("--qos="+q)
    command=args.command[1:] if args.command[:1]==["--"] else args.command
    token = None
    if args.image is not None:
        token = containers.request(args, command)
        command = containers.wrapper("start", token)
    elif args.keep or args.workdir or args.volume:
        parser.error("--keep、-v 和 -w 需要 --image")
    if interactive:
        # A submission made inside another job must request its own allocation.
        env = {k: v for k, v in os.environ.items()
               if not k.startswith(("SLURM_JOB_", "SLURM_STEP_", "SLURM_HET_", "SLURM_PACK_"))
               and k not in ("SLURM_JOBID", "SLURM_NODELIST", "SLURM_NNODES")}
        print("交互作业 · 等卡时可在另一终端运行 npu-job queue --watch", file=sys.stderr, flush=True)
        sys.exit(interactive_session.launch(BIN/"srun", opts, command, env))
    if not command:
        parser.error("请在 -- 后给出启动命令")
    epoch = current_epoch()
    output = None
    if epoch != "initial" and "SBATCH_OUTPUT" not in os.environ:
        output = "slurm-%j-" + epoch[:12] + ".out"
        opts.append("--output=" + output)
    if args.json:
        opts.append("--parsable")
    result=subprocess.run([BIN/"sbatch",*opts,"--wrap=exec "+shlex.join(command)],text=True,stdout=subprocess.PIPE)
    if args.json:
        if result.returncode:
            failure("submit_failed", "sbatch rejected submission", sbatch_status=result.returncode)
        job = result.stdout.strip().split(";")[0]
        if not job.isdecimal():
            failure("submission_unconfirmed", "check queue before retrying")
        if token:
            try:
                containers.register(token, job)
            except (OSError, ValueError, RuntimeError) as err:
                failure("submitted_registration_failed", str(err), job=job)
        log = None if "SBATCH_OUTPUT" in os.environ or "SBATCH_ARRAY_INX" in os.environ else (
            output or "slurm-%j.out").replace("%j", job)
        print(json.dumps(dict(schema=1, id=job, epoch=epoch, cluster=SITE["cluster"], log=log,
                              qos=q, requested=n, requested_devices=dev or None)))
        return
    print(result.stdout,end="")
    if result.returncode: sys.exit(result.returncode)
    match=re.search(r"Submitted batch job (\d+)",result.stdout)
    if match:
        if output:
            print("作业日志", output.replace("%j", match[1]))
        if token:
            containers.register(token, match[1])
        print("Device",device_list(sum(1<<i for i in dev)) if dev else f"任意 {n}",
              "· QoS",q, "· 回填", "关" if args.no_backfill else "开",
              "· npu-job show",match[1])


def failure(code, message, status=1, **extra):
    print(json.dumps(dict(schema=1, error=dict(code=code, message=message), **extra), ensure_ascii=False))
    raise SystemExit(status)


def entry():
    argv = sys.argv[1:]
    options = argv[:argv.index("--")] if "--" in argv else argv
    machine = (options[:1] and options[0] in ("submit", "policy", "allocation", "devices", "show", "queue", "status")
               and "--json" in options)
    try:
        main()
    except SystemExit as exc:
        if machine and exc.code == 2:
            failure("invalid_arguments", "invalid command arguments", 2)
        raise
    except (OSError, ValueError, RuntimeError, KeyError, subprocess.SubprocessError) as err:
        if machine:
            failure("unavailable", str(err))
        sys.exit(str(err))


if __name__=="__main__":
    entry()
