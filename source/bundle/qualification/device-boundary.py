#!/usr/bin/env python3
"""One controlled hardware check per process. Default: grant only, no driver calls."""
import argparse
import ctypes
import errno
import json
import os
from pathlib import Path
import subprocess
import time


def numbers(raw):
    result = [int(i) for i in raw.split(",")]
    if not result or len(set(result)) != len(result) or not all(0 <= i < 32 for i in result):
        raise argparse.ArgumentTypeError("expected unique logical Device IDs in 0..31")
    return sorted(result)


def allocation(container):
    if container:
        raw = json.loads(Path("/run/npu-job/allocation.json").read_text())
        return dict(id=raw["allocation_id"], devices=raw["devices"], step=None,
                    step_devices=None, generation=raw["generation"], attempt=raw["attempt"])
    view = json.loads(subprocess.check_output(["npu-job","allocation","--json"],timeout=10))
    a = view["allocation"]
    return dict(id=a["id"], devices=a["host_devices"], step=view["step"]["id"],
                step_devices=view["step"]["host_devices"], generation=a["generation"], attempt=a["attempt"])


def check_nodes(allowed, excluded, container):
    result = {}
    for i in allowed + excluded:
        try:
            fd = os.open(f"/dev/davinci{i}", os.O_RDWR | os.O_CLOEXEC)
        except OSError as exc:
            if i in allowed or not (exc.errno in (errno.EACCES,errno.EPERM) or
                                    (container and exc.errno == errno.ENOENT)):
                raise
            result[i] = errno.errorcode[exc.errno]
        else:
            os.close(fd)
            if i in excluded:
                raise RuntimeError(f"unassigned Device {i} opened")
            result[i] = "opened"
    return result


def runtime_mapping(acl, expected):
    count = ctypes.c_uint()
    rc = acl.aclrtGetDeviceCount(ctypes.byref(count))
    if rc or count.value != len(expected):
        raise RuntimeError(f"unexpected CANN device count {count.value}, rc={rc}")
    mapping = []
    for logical in range(count.value):
        host = ctypes.c_int(-1)
        rc = acl.aclrtGetPhyDevIdByUserDevId(logical,ctypes.byref(host))
        if rc or host.value not in expected or host.value in mapping:
            raise RuntimeError(f"invalid mapping logical={logical}, host={host.value}, rc={rc}")
        mapping.append(host.value)
    return mapping


def run(args, result):
    if not args.container and os.geteuid() == 0:
        raise PermissionError("use an ordinary test account in its allocated job")
    grant = allocation(args.container)
    result["grant"] = grant
    if sorted(grant["devices"]) != args.expect or (grant["step_devices"] is not None and
                                                   sorted(grant["step_devices"]) != args.expect):
        raise RuntimeError("expected full job/step grant does not match")
    if args.check == "grant":
        return
    if not args.maintenance:
        raise ValueError("device access requires an approved maintenance window and --maintenance")
    if args.check == "nodes":
        result["access"] = check_nodes(args.expect,args.excluded,args.container)
        return
    if args.check == "cann":
        acl = ctypes.CDLL(args.library)
        rc = acl.aclInit(None)
        if rc:
            raise RuntimeError(f"aclInit: {rc}")
        try:
            result["logical_to_host"] = runtime_mapping(acl,args.expect)
        finally:
            if acl.aclFinalize():
                raise RuntimeError("aclFinalize failed")
        return

    # Start torch in its own fresh process, with no preceding raw open or aclInit probe.
    import torch
    import torch_npu
    torch.set_num_threads(1)
    torch.npu.init()
    if torch.npu.device_count() != len(args.expect):
        raise RuntimeError("unexpected torch_npu device count")
    result["logical_to_host"] = runtime_mapping(ctypes.CDLL(args.library),args.expect)
    tensors = []
    for logical, host in enumerate(result["logical_to_host"]):
        target = torch.device("npu",logical)
        x = torch.zeros((50,50),device=target,dtype=torch.float32)
        x.add_(1)
        torch.npu.synchronize(target)
        if x.device.index != logical or x.sum().item() != 2500:
            raise RuntimeError(f"torch result on Device {host} is incorrect")
        tensors.append(x)
    result["resident"] = len(tensors)
    print(json.dumps(dict(result, stage="resident")),flush=True)
    time.sleep(args.hold)
    for x in tensors:
        if x.sum().item() != 2500:
            raise RuntimeError("tensor changed during hold")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--expect",type=numbers,required=True)
    parser.add_argument("--container",action="store_true")
    parser.add_argument("--check",choices=("grant","nodes","cann","torch"),default="grant")
    parser.add_argument("--maintenance",action="store_true")
    parser.add_argument("--excluded",type=numbers,default=[])
    parser.add_argument("--library",default="libacl_rt.so")
    parser.add_argument("--hold",type=int,default=0)
    args = parser.parse_args()
    if args.excluded and (args.check!="nodes" or set(args.expect) & set(args.excluded)):
        parser.error("--excluded only for disjoint negative node checks")
    if not 0 <= args.hold <= 7200 or (args.hold and args.check!="torch"):
        parser.error("--hold 0..7200 only for torch")
    result = dict(check=args.check,expected=args.expect,container=args.container,pid=os.getpid(),start=time.time())
    try:
        run(args,result)
    except Exception as exc:
        print(json.dumps(dict(result,ok=False,error=str(exc)[:500],end=time.time())),flush=True)
        return 1
    print(json.dumps(dict(result,ok=True,end=time.time())),flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
