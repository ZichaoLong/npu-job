"""Trusted host-side Slurm placement for the unified hierarchy."""
from pathlib import Path
import os
import re

ROOT = Path("/sys/fs/cgroup")


def parent(site):
    return "user.slice" if site["resource_pool"] == "shared" else "system.slice"


def scope(site):
    return f"/{parent(site)}/slurmstepd.scope"


def membership(pid):
    lines = Path(f"/proc/{pid}/cgroup").read_text().splitlines()
    if len(lines) != 1 or not lines[0].startswith("0::/"):
        raise RuntimeError("expected a unified host cgroup")
    return lines[0][3:]


def task_job(path, site):
    """Match only Slurm's user subtree, including nested task cgroups."""
    head = scope(site) + "/"
    if path.startswith(head):
        match = re.fullmatch(r"job_(\d+)/step_[^/]+/user/task_[^/]+(?:/.*)?", path[len(head):])
        if match:
            return int(match[1])
    return None


def require_scope(site):
    path = ROOT / scope(site)[1:]
    # A missing mount/scope is not evidence that a lease has drained.
    if not (path / "cgroup.events").is_file() or not (ROOT / "cgroup.controllers").is_file():
        raise RuntimeError("Slurm v2 scope unavailable: " + str(path))
    return path


def tasks(site, native):
    root = require_scope(site) / f"job_{int(native)}"
    live = set()
    # Enumerate user processes recursively. Only a group that disappeared
    # during traversal is benign. Propagate permission and I/O errors.
    def visit(path):
        try:
            live.update(map(int, (path / "cgroup.procs").read_text().split()))
            with os.scandir(path) as children:
                for child in children:
                    if child.is_dir(follow_symlinks=False):
                        visit(path / child.name)
        except FileNotFoundError:
            if path.exists():
                raise
    try:
        with os.scandir(root) as steps:
            for step in steps:
                if step.name.startswith("step_") and step.is_dir(follow_symlinks=False):
                    visit(root / step.name / "user")
    except FileNotFoundError:
        if root.exists():
            raise
    require_scope(site)
    return live
