"""Run an interactive allocation and measure its first usable Bash prompt."""
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import time

from settings import SITE
from status_data import read_queue
from policy import TERMINAL_TARGET


def report_prompt():
    job = os.environ.get("SLURM_JOB_ID", "")
    if not job.isdecimal() or not os.isatty(0):
        return
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as control:
            control.settimeout(3)
            control.connect("/run/npu-job-scheduler/control.sock")
            control.sendall(("terminal-ready " + job).encode())
            control.recv(128)
    except OSError:
        pass  # The interactive terminal remains usable during a telemetry outage.


def existing_job(binary):
    result = subprocess.run([binary.parent / "squeue", "-h", "-u", str(os.getuid()),
                             "-p", SITE["cluster"] + "-interactive", "-o", "%i"],
                            text=True, capture_output=True, timeout=5)
    return next((v for v in result.stdout.split() if v.isdecimal()), None)


def launch(binary, options, command, env):
    active = existing_job(binary)
    if active:
        sys.exit(f"已有未结束交互作业 {active}，可用 npu-job show {active} 查看")
    shell = ["/bin/bash", "--rcfile", str(Path(__file__).with_name("interactive.bash")), "-i"]
    started = time.monotonic()
    proc = subprocess.Popen([binary, *options, "--nodes=1", "--ntasks=1", "--pty", *(command or shell)], env=env)
    def forward(signum, _frame):
        if proc.poll() is None:
            proc.send_signal(signum)
    for signum in (signal.SIGHUP, signal.SIGTERM):
        signal.signal(signum, forward)
    reminded = False
    while True:
        try:
            code = proc.wait(timeout=None if reminded else max(0, started + TERMINAL_TARGET - time.monotonic()))
            break
        except KeyboardInterrupt:
            # The terminal also delivers SIGINT to the foreground srun.
            continue
        except subprocess.TimeoutExpired:
            reminded = True
            try:
                job = next((j for j in read_queue()["jobs"] if j["uid"] == os.getuid() and j["interactive"]
                            and j["state"] in ("pending", "restore", "starting")), None)
                if job:
                    print(f'已等 {TERMINAL_TARGET/60:g} 分钟 · Job {job["key"]} · {job["reason"] or "等待终端启动"}。可继续等，或按 Ctrl-C 取消。',
                          file=sys.stderr, flush=True)
            except (OSError, ValueError):
                pass
    if code:
        active = existing_job(binary)
        if active:
            print(f"已有未结束交互作业 {active} · npu-job show {active}", file=sys.stderr)
    return code if code >= 0 else 128-code


if __name__ == "__main__":
    report_prompt()
