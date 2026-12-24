"""Show the allocated host devices and the application runtime IDs."""
import errno
import json
from allocation import grant, step_info
import os
from unified import membership, task_job
from settings import SITE
from adapters.cann import data_device, show_runtime_ids, runtime_ids


def devices(machine=False):
    path = membership("self")
    job = task_job(path, SITE)
    if job is None:
        raise ValueError("此命令在 Slurm 作业内运行 / run inside a Slurm job")
    native = str(job)
    data = grant(native)
    hosts = data["devices"]
    step = step_info(dict(data,cluster=SITE["cluster"],node=SITE["node"]),path)
    scope = step["host_devices"] if step["host_devices"] is not None else hosts
    denied, errors = [], []
    current=[]
    busy=[]
    for device in scope:
        try:
            fd=os.open(data_device(device),os.O_RDWR|os.O_CLOEXEC)
        except PermissionError:
            denied.append(device)
            continue
        except OSError as error:
            if error.errno != errno.EBUSY:
                if machine:
                    errors.append(dict(host_id=device, errno=error.errno))
                    continue
                raise
            busy.append(device)
            continue
        os.close(fd)
        current.append(device)
    if machine:
        result = dict(data, schema=1, step=step, opened=current, busy=busy, denied=denied, errors=errors,
                      probed_devices=scope, device_map=None, mapping_complete=None,
                      mapping_state="busy" if busy else "unavailable")
        if current and not busy and not errors:
            try:
                value = runtime_ids(current, SITE)
                if value is not None:
                    result.update(device_map=value, mapping_state="verified",
                                  mapping_complete={v["host_id"] for v in value} == set(scope))
            except (RuntimeError, AttributeError, OSError) as exc:
                result.update(mapping_state="failed", reason=str(exc))
        print(json.dumps(result))
        return
    print("Slurm JobID",native,"· 作业 Device / job host IDs",",".join(map(str,hosts)))
    if step["host_devices"] is not None and scope != hosts:
        print("当前作业步 / step host IDs", ",".join(map(str,scope)))
    if denied:
        print("当前进程打开被拒绝 / denied Device", ",".join(map(str,denied)), "· 请核对作业步和访问权限")
    if busy:
        # A second open can fail while the training process owns the device.
        # Keep the allocation separate from successfully probed step devices.
        print("设备忙 / busy Device", ",".join(map(str, busy)), "· 驱动返回 EBUSY，无法据此判断占用者或计算负载")
        if current:
            print("本次可打开的 Device / opened host IDs", ",".join(map(str, current)))
        return
    if current:
        show_runtime_ids(current, SITE)
