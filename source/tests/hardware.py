"""Small hardware acceptance workloads. Run as the tested UID in its own work directory."""
import argparse
import ctypes
import datetime
import json
import os
from pathlib import Path
import resource
import sys
import time

import torch
import torch_npu

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from settings import SITE


def report(kind, **fields):
    record = dict(kind=kind, pid=os.getpid(), uid=os.geteuid(), **fields)
    os.write(1, (json.dumps(record) + "\n").encode())


def local_device(host):
    acl = ctypes.CDLL(SITE["runtime_library"])
    for local in range(torch.npu.device_count()):
        physical=ctypes.c_int(-1)
        rc=acl.aclrtGetPhyDevIdByUserDevId(local,ctypes.byref(physical))
        if rc:
            raise RuntimeError(f"CANN device mapping failed for ordinal {local}: {rc}")
        if physical.value==host:
            return torch.device("npu",local)
    raise PermissionError(f"host Device {host} is outside this runtime allocation")


def tensor_probe(devices, hold):
    tensors, values = [], []
    for physical in devices:
        target = local_device(physical)
        tensor = torch.zeros((1, 1), dtype=torch.float32, device=target)
        value = (tensor + 1).item()
        torch.npu.synchronize(target)
        assert tensor.device.type == "npu" and value == 1
        tensors.append(tensor)
        values.append(int(value))
    report("resident", devices=devices, values=values, ordinals=[t.device.index for t in tensors],
           cgroups=Path("/proc/self/cgroup").read_text().splitlines())
    time.sleep(hold)
    if os.environ.get("SLURM_JOB_ID") and len(devices) < SITE["devices"]:
        outside=torch.npu.device_count()
        try:
            torch.zeros((1,1),device=f"npu:{outside}").item()
        except (RuntimeError,IndexError) as err:
            report("ordinal_denied",ordinal=outside,detail=str(err).splitlines()[0][:220])
        else:
            raise RuntimeError("unassigned CANN ordinal unexpectedly usable")


def matrix(device, seconds, host=None, batch=1):
    generator = torch.Generator().manual_seed(411)
    for size in (2048, 4096):
        a = torch.rand(size, size, dtype=torch.float16, generator=generator) - 0.5
        b = torch.rand(size, size, dtype=torch.float16, generator=generator) - 0.5
        reference = a[:3].float() @ b[:, :5].float()
        x, y = a.to(device), b.to(device)
        if batch>1:
            x=x.expand(batch,-1,-1).contiguous()
            y=y.expand(batch,-1,-1).contiguous()
        result = x @ y
        for sample in ((result[0],result[-1]) if batch>1 else (result,)):
            torch.testing.assert_close(sample[:3,:5].cpu().float(),reference,rtol=0.01,atol=0.05)
        del sample
        start, repeats = time.monotonic(), 0
        while time.monotonic() - start < seconds:
            for _ in range(8):
                result = x @ y
            torch.npu.synchronize(device)
            repeats += 8
        report("matrix",device=str(device),host=host,rank=int(os.environ.get("LOCAL_RANK",0)),
               batch=batch,size=size,iterations=repeats,seconds=round(time.monotonic()-start,3),
               peak=torch.npu.max_memory_allocated(device),host_maxrss_kib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)


def training(device, restore):
    torch.manual_seed(403)
    model = torch.nn.Linear(512, 16).to(device)
    optimizer = torch.optim.AdamW(model.parameters(), lr=0.001)
    x = torch.linspace(-1, 1, 32 * 512).reshape(32, 512).to(device)
    path = Path("state.pt")
    if restore:
        state = torch.load(path, map_location=device, weights_only=True)
        model.load_state_dict(state["model"])
        optimizer.load_state_dict(state["optimizer"])
        assert state["step"] == 1
    for step in (range(2, 3) if restore else range(1, 3)):
        optimizer.zero_grad()
        loss = model(x).float().square().mean()
        loss.backward()
        optimizer.step()
        torch.npu.synchronize(device)
        if step == 1:
            torch.save(dict(model=model.state_dict(), optimizer=optimizer.state_dict(), step=step),
                       path.with_suffix(".tmp"))
            path.with_suffix(".tmp").replace(path)
    weights = model.weight.detach().float().cpu()
    if restore:
        torch.testing.assert_close(weights, torch.load("expected.pt", weights_only=True),
                                   atol=1e-6, rtol=1e-5)
    else:
        torch.save(weights, "expected.pt")
    report("resume" if restore else "train", step=step, loss=loss.item())
    if os.environ.get("SLURM_JOB_ID"): time.sleep(3)


def collective(devices, seconds):
    import torch.distributed as dist
    rank = int(os.environ["LOCAL_RANK"])
    size = int(os.environ["WORLD_SIZE"])
    device = local_device(devices[rank])
    report("worker", device=devices[rank], rank=rank, start=Path("/proc/self/stat").read_text().rsplit(")",1)[1].split()[19])
    torch.npu.set_device(device)
    dist.init_process_group("hccl", timeout=datetime.timedelta(seconds=100))
    expected = size * (size + 1) / 2
    try:
        for mb in (1, 8, 32):
            payload = torch.empty(mb * 1024**2 // 4, device=device, dtype=torch.float32)
            start, rounds = time.monotonic(), 0
            while True:
                payload.fill_(rank + 1)
                dist.all_reduce(payload)
                torch.npu.synchronize(device)
                assert payload[0].item() == expected and payload[-1].item() == expected
                rounds += 1
                # Rank zero chooses a common stop iteration for all peers.
                stop = torch.tensor([int(rank == 0 and time.monotonic() - start >= seconds)],
                                    dtype=torch.int32, device=device)
                dist.broadcast(stop, src=0)
                if stop.item():
                    break
            report("allreduce", rank=rank, device=devices[rank], world=size, mib=mb, rounds=rounds,
                   seconds=round(time.monotonic()-start, 3), value=expected)
    finally:
        dist.destroy_process_group()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("case", choices=("probe", "matrix", "multimatrix", "train", "resume", "collective"))
    parser.add_argument("ids")
    parser.add_argument("--seconds", type=float, default=15)
    args = parser.parse_args()
    ids = list(map(int, args.ids.split(",")))
    assert ids and len(ids) == len(set(ids)) and min(ids) >= 0 and max(ids) < SITE["devices"]
    torch.set_num_threads(1)
    if args.case == "collective":
        collective(ids, args.seconds)
    elif args.case == "probe":
        tensor_probe(ids, args.seconds)
    else:
        host=ids[int(os.environ["LOCAL_RANK"])] if args.case=="multimatrix" else ids[0]
        target = local_device(host)
        torch.npu.set_device(target)
        if args.case in ("matrix","multimatrix"):
            matrix(target,args.seconds,host,8 if args.case=="multimatrix" else 1)
        else:
            training(target, args.case == "resume")
