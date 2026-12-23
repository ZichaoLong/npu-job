"""Show the allocated host devices and the application runtime IDs."""
import errno
import json
from allocation import grant
import os
from unified import membership, task_job
from settings import SITE
from adapters.cann import data_device, show_runtime_ids, runtime_ids


def devices(machine=False):
    job = task_job(membership("self"), SITE)
    if job is None:
        raise ValueError("此命令在 Slurm 作业内运行 / run inside a Slurm job")
    native = str(job)
    data = grant(native)
    hosts = data["devices"]
    denied, errors = [], []
    current=[]
    busy=[]
    for device in hosts:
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
        result = dict(data, schema=1, opened=current, busy=busy, denied=denied, errors=errors,
                      device_map=None, mapping_state="busy" if busy else "unavailable")
        if current and not busy and not errors:
            try:
                value = runtime_ids(current, SITE)
                if value is not None:
                    result.update(device_map=value, mapping_state="verified")
            except (RuntimeError, AttributeError, OSError) as exc:
                result.update(mapping_state="failed", reason=str(exc))
        print(json.dumps(result))
        return
    print("Slurm JobID",native,"· 作业 Device / job host IDs",",".join(map(str,hosts)))
    if busy:
        # A second open can fail while the training process owns the device.
        # Keep the allocation separate from successfully probed step devices.
        print("设备忙 / busy Device", ",".join(map(str, busy)), "· 暂无法核对应用编号")
        if current:
            print("本次可打开的 Device / opened host IDs", ",".join(map(str, current)))
        return
    if current!=hosts:print("当前作业步 / step host IDs",",".join(map(str,current)))

    show_runtime_ids(current, SITE)
