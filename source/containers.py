"""Owner-side Podman adapter. The scheduler never runs a user's container engine."""
import json
import os
from pathlib import Path, PurePosixPath
import re
import secrets
import shlex
import socket
import subprocess
import sys
import tempfile
import time

from adapters.cann import data_device, device_paths
from settings import SITE, current_epoch
from unified import membership, task_job

CONFIG = Path("/etc/npu-job/containers.json")
STATE = Path.home() / ".local/state/npu-job/containers"
GRANTS = Path("/var/lib/npu-job-scheduler/grants")
HEX = r"[0-9a-f]{64}"


def config():
    if not os.getuid():
        raise ValueError("镜像作业仅支持普通账户的 Rootless Podman")
    if not CONFIG.exists():
        raise ValueError("本站未启用镜像作业，请联系管理员，或省略 --image 直接运行")
    options = json.loads(CONFIG.read_text())
    if not Path(options["podman"]).is_absolute() or not all(
            Path(v).is_absolute() and ":" not in v for v in options.get("driver_paths", [])):
        raise ValueError("invalid containers.json")
    return options


def engine():
    binary = config()["podman"]
    os.environ.setdefault("XDG_RUNTIME_DIR", "/run/user/" + str(os.getuid()))
    return [binary, "--remote=false"]


def run(*command, check=True, timeout=30):
    proc = subprocess.run([*engine(), *command], stdin=subprocess.DEVNULL,
                          text=True, capture_output=True, timeout=timeout)
    if check and proc.returncode:
        raise ValueError((proc.stderr or "Podman command failed").strip())
    return proc


def save(path, data):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w") as out:
            json.dump(data, out)

        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def directory(token):
    if not re.fullmatch("[a-f0-9]{24}", token):
        raise ValueError("invalid submission")
    return STATE / "runs" / token


def volume(spec):
    parts = spec.split(":")
    if len(parts) not in (2, 3) or (len(parts) == 3 and parts[2] not in ("ro", "rw")):
        raise ValueError("挂载格式为 -v 宿主路径:/容器路径[:ro|rw]")
    host, dest = parts[:2]
    target = PurePosixPath(dest)
    if not host or not target.is_absolute() or ".." in target.parts or dest.startswith("//") or str(target) == "/":
        raise ValueError("请指定宿主路径及容器内的绝对路径")
    if any(v in (target, *target.parents) for v in map(PurePosixPath, ("/dev", "/proc", "/sys", "/run/npu-job"))):
        raise ValueError("挂载点与设备或运行时目录冲突")
    source = Path(host).expanduser().resolve(strict=True)
    if ":" in str(source):
        raise ValueError("宿主路径不能包含冒号")
    return f"{source}:{target}:{parts[2] if len(parts)==3 else 'rw'}"


def commit_config(original):
    # Podman merges --config into the stopped container. Omitting these
    # fields would preserve the job's -w or even a one-off debug command.
    result = dict(original)
    if not result.get("WorkingDir"):
        result["WorkingDir"] = "/"
    if not (result.get("Cmd") or result.get("Entrypoint")):
        result["Cmd"] = ["/bin/bash"]
    return result


def request(args, command):
    if args.keep and not args.interactive:
        raise ValueError("--keep 仅用于 --interactive --image 调试")
    if not args.image or args.image.startswith("-") or any(c.isspace() for c in args.image):
        raise ValueError("请指定本地镜像名或 ID")
    mounts = list(map(volume, args.volume))
    if len(set(m.split(":")[1] for m in mounts)) != len(mounts):
        raise ValueError("容器内的挂载点不能重复")
    if args.workdir is not None and not PurePosixPath(args.workdir).is_absolute():
        raise ValueError("-w 需要容器内的绝对路径")
    info = run("image", "inspect", args.image, check=False)
    if info.returncode:
        raise ValueError("请先在作业外用 podman images 确认镜像，提交时不自动拉取。\n" + info.stderr.strip())
    image = json.loads(info.stdout)[0]
    iid = image["Id"].removeprefix("sha256:")
    if not re.fullmatch(HEX, iid):
        raise ValueError("invalid Podman image ID")
    token = secrets.token_hex(12)
    root = directory(token)
    # A private temporary tag shields an untagged parent from ordinary dangling-image cleanup.
    # A public read-only store is versioned by the administrator and must never be copied.
    stores = run("images", "-a", "--no-trunc", "--format", "{{.ID}} {{.ReadOnly}}").stdout
    private = any(row.split() == ["sha256:" + iid, "false"] for row in stores.splitlines())
    data = dict(image=args.image, image_id=iid, interactive=args.interactive, keep=args.keep,
                private=private, volumes=mounts, workdir=args.workdir, command=command,
                epoch=current_epoch(), created=time.time(), token=token, uid=os.getuid())
    if args.keep:
        save(root / "config.json", commit_config(image.get("Config") or {}))
    save(root / "request.json", data)
    save(STATE / "pending" / token, {})
    if private:
        run("tag", iid, pin(token))
    print("镜像", args.image, "· 固定 ID", iid[:12], file=sys.stderr)
    return token


def pin(token):
    return "localhost/npu-job-pin:" + token


def job_index(job, epoch):
    if epoch == "initial":
        return STATE / "jobs" / job
    return STATE / "epochs" / epoch / "jobs" / job


def register(token, job):
    root = directory(token)
    if not job.isdecimal():
        raise ValueError("invalid job ID")
    epoch = current_epoch()
    if json.loads((root / "request.json").read_text()).get("epoch", "initial") != epoch:
        raise ValueError("调度历史已经归零，请重新提交镜像作业")
    save(root / "job", job)
    save(job_index(job, epoch), token)


def lookup(job):
    if not job.isdecimal() or not os.getuid():
        return None
    try:
        epoch = current_epoch()
        root = directory(json.loads(job_index(job, epoch).read_text()))
        data = json.loads((root / "request.json").read_text())
        if (data.get("epoch", "initial") != epoch or data["uid"] != os.getuid()
                or json.loads((root / "job").read_text()) != job):
            return None
        result = {k: data[k] for k in ("image", "image_id", "interactive", "keep")}
        result["job"] = job
        if (root / "current").exists():
            number = json.loads((root / "current").read_text())
            result.update(json.loads((root / str(int(number))).read_text()))
            if data["keep"] and result.get("id"):
                result["save_command"] = shlex.join(["podman", "commit", "--config",
                    str(root / "config.json"), result["id"], f"localhost/my-project:job-{job}"])
        return result
    except FileNotFoundError:
        return None


def describe(data):
    print("镜像", data["image"], "· ID", data["image_id"])
    if "name" in data:
        print("容器", data["name"], "· 分配轮次", data["attempt"],
              "· 退出后" + ("保留" if data["keep"] else "移除"))
    if data.get("save_command"):
        print("退出并确认容器已停止后，可另取新标签保存。保存成功再移除容器。")
        print(data["save_command"])
        print("podman rm", data["id"])


def allocation():
    # Podman start/exec can request a user-manager scope even when the
    # container itself has --cgroups=disabled. Keep the engine and conmon
    # inside this step. Do not change the user's login session or engine.
    os.environ["DBUS_SESSION_BUS_ADDRESS"] = "unix:path=/dev/null"
    job = task_job(membership("self"), SITE)
    if job is None:
        raise ValueError("容器入口须在 Slurm 作业步中执行")
    job = str(job)
    uid, generation, mask, _, attempt = (GRANTS / job).read_text().split()
    if int(uid) != os.getuid() or not int(mask, 16):
        raise ValueError("allocation identity mismatch")
    devices = [i for i in range(SITE["devices"]) if int(mask, 16) & (1 << i)]
    return dict(job=job, generation=int(generation), attempt=int(attempt), devices=devices)


def wrapper(*args):
    return [sys.executable, "-EsB", str(Path(__file__).resolve()), *args]


def launch(token):
    root = directory(token)
    data = json.loads((root / "request.json").read_text())
    alloc = allocation()
    if data["uid"] != os.getuid() or not re.fullmatch(HEX, data["image_id"]):
        raise ValueError("invalid container request")
    register(token, alloc["job"])
    name = f"npu-job-{alloc['job']}-{alloc['attempt']}-{token[:10]}"
    record = root / str(alloc["attempt"])
    item = dict(alloc, name=name)
    save(record, item)
    save(root / "current", alloc["attempt"])
    # The job context is a read-only mount. No job ID, host proxy, ticket or
    # device number is injected into the image environment or labels.
    context = root / ("allocation-" + record.name)
    save(context / "allocation.json", alloc)
    context.chmod(0o755)
    (context / "allocation.json").chmod(0o644)
    options = config()
    argv = ["create", "--pull=never", "--name", name, "--http-proxy=false",
            "--cgroups=disabled", "--group-add=keep-groups", "--network=host",
            "--add-host", socket.gethostname() + ":127.0.0.1",
            "--shm-size", options.get("shm_size", "4g"), "--image-volume=ignore",
            "-v", str(context) + ":/run/npu-job:ro"]
    for path in device_paths(SITE)[SITE["devices"]:] + list(map(data_device, alloc["devices"])):
        argv.extend(["--device", path])
    for path in options.get("driver_paths", []):
        argv.extend(["-v", f"{path}:{path}:ro"])
    for spec in data["volumes"]:
        argv.extend(["-v", spec])
    if data["workdir"]:
        argv.extend(["-w", data["workdir"]])
    command = data["command"]
    if data["interactive"]:
        argv.append("-it")
        if not command:
            argv.append("--entrypoint=/bin/bash")
            command = ["-i"]
    if not data["keep"]:
        argv.append("--rm")
    result = run(*argv, data["image_id"], *command, timeout=90)
    cid = result.stdout.strip()
    if not re.fullmatch(HEX, cid):
        raise ValueError("Podman did not return a container ID")
    item.update(id=cid)
    save(record, item)
    print("Job", alloc["job"], "· 容器", name, "· Device", alloc["devices"], file=sys.stderr, flush=True)
    if data["keep"]:
        print("退出后在作业外运行 npu-job show", alloc["job"], "查看保存命令", file=sys.stderr, flush=True)
    cmd = engine() + ["start", "--attach", "--sig-proxy"]
    if data["interactive"]:
        cmd.append("--interactive")
        from interactive_session import report_prompt
        report_prompt()
    os.execv(cmd[0], [*cmd, cid])


def enter(job, tty, command):
    alloc = allocation()
    data = lookup(job)
    if not data or not data.get("id") or not all(data.get(k) == v for k, v in alloc.items()):
        raise ValueError("本轮容器尚未就绪或已退出，请稍后重试，或用 connect --host 进入宿主作业步")
    cmd = engine() + ["exec", "-it" if tty else "-i", data["id"], *command]
    os.execv(cmd[0], cmd)


def container_info(key):
    result = run("container", "inspect", key, check=False)
    if result.returncode:
        if run("container", "exists", key, check=False).returncode == 1:
            return None
        raise ValueError(result.stderr.strip())
    return json.loads(result.stdout)[0]


def process_present(pid):
    # kill(0) also detects a PID hidden from this account in procfs.
    if not pid or int(pid) <= 0:
        return False
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    return True


def reconcile_attempt(root, request_data, path, job):
    from unified import require_scope
    item = json.loads(path.read_text())
    name = f"npu-job-{job}-{int(path.name)}-{root.name[:10]}"
    if item["name"] != name or item["job"] != job:
        raise ValueError("unexpected container registration")
    # Do not signal a container if this ID has been reused, a step still
    # exists, or an inspected PID (including a recycled PID) is alive.
    if (GRANTS / job).exists() or (require_scope(SITE) / ("job_" + job)).exists():
        return False
    info = container_info(item.get("id", name))
    if not info:
        return True
    cid = info["Id"]
    if (not re.fullmatch(HEX, cid) or info["Name"].lstrip("/") != name or
            item.get("id", cid) != cid or info["Image"].removeprefix("sha256:") != request_data["image_id"]):
        raise ValueError("container identity mismatch")
    state = info["State"]
    for field in ("Pid", "ConmonPid"):
        pid = int(state.get(field) or 0)
        if process_present(pid):
            return False
    if state["Status"] in ("running", "paused", "stopping"):
        # A killed conmon can leave an orphaned running flag. Only the exact
        # recorded container is eligible, never all containers of this owner.
        if not item.get("id"):
            return False
        run("stop", "--time=1", cid, check=False)
        info = container_info(cid)
        if not info:
            return True
        if info["State"]["Status"] in ("running", "paused", "stopping"):
            if request_data["keep"]:
                return False
            if any(process_present(info["State"].get(k)) for k in ("Pid", "ConmonPid")):
                return False
            run("rm", "--force", "--time=1", cid)
            return True
    if not request_data["keep"]:
        run("rm", cid)
    return True


def reconcile(token, active):
    root = directory(token)
    request_data = json.loads((root / "request.json").read_text())
    if request_data["uid"] != os.getuid() or request_data["token"] != token:
        raise ValueError("unexpected owner")
    job = json.loads((root / "job").read_text()) if (root / "job").exists() else ""
    if job:
        if not job.isdecimal() or job in active:
            return
        for path in root.iterdir():
            if path.name.isdecimal() and not reconcile_attempt(root, request_data, path, job):
                return
    elif active or time.time() - request_data["created"] < 86400:
        return
    if request_data["private"]:
        result = run("image", "inspect", "--format", "{{.Id}}", pin(token), check=False)
        if result.returncode and run("image", "exists", pin(token), check=False).returncode != 1:
            raise ValueError("cannot check local image")
        if not result.returncode and result.stdout.strip() == request_data["image_id"]:
            run("untag", request_data["image_id"], pin(token))
    if not job:
        (root / "config.json").unlink(missing_ok=True)
        (root / "request.json").unlink(missing_ok=True)
    else:
        # Keep the owner-facing receipt, not commands or mount paths.
        save(root / "request.json", {k: v for k, v in request_data.items()
                                     if k not in ("volumes", "workdir", "command")})
    (STATE / "pending" / token).unlink(missing_ok=True)
    if not job:
        root.rmdir()


def sweep():
    from status_data import read_queue
    if not os.getuid():
        raise ValueError("run in the owner's session")
    pending = list((STATE / "pending").glob("*"))
    if not pending:
        return
    view = read_queue()
    if abs(time.time() - view["at"]) > 10:
        return
    mine = [j for j in view["jobs"] if j["uid"] == os.getuid()]
    active = {str(j["native"]) for j in mine}
    active.update(j["key"] for j in mine)
    # The scheduler snapshot may not include a just-submitted script yet.
    result = subprocess.check_output([Path(SITE["client_bin"]) / "squeue", "-h", "-u",
                                      str(os.getuid()), "-o", "%i"], timeout=8, text=True)
    active.update(result.split())
    for path in pending:
        try:
            if time.time() - path.stat().st_mtime >= 10:
                reconcile(path.name, active)
        except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError) as err:
            print("容器状态待复查", path.name, err, file=sys.stderr)


if __name__ == "__main__":
    try:
        if sys.argv[1] == "start":
            launch(sys.argv[2])
        elif sys.argv[1] == "exec":
            enter(sys.argv[2], sys.argv[3] == "tty", sys.argv[4:])
        elif sys.argv[1:] == ["sweep"]:
            sweep()
        else:
            raise ValueError("use npu-job submit or connect")
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError) as error:
        sys.exit("容器操作失败 · " + str(error))
