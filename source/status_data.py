"""One read-only view for the public command and dashboard."""
import json
from functools import lru_cache
from pathlib import Path
import time
from urllib.request import urlopen
from settings import SITE

RUNTIME = Path("/run/npu-job-scheduler")


@lru_cache(maxsize=1)
def hardware_snapshot(path, signature):
    """Reuse the parsed, read-only snapshot until the atomic writer replaces it."""
    return json.loads(path.read_bytes())


def remote_json(endpoint):
    with urlopen(SITE["snapshot_url"].rstrip("/") + endpoint, timeout=4) as response:
        data = response.read(8 * 1024 * 1024 + 1)
    if len(data) > 8 * 1024 * 1024:
        raise ValueError("Snapshot exceeds size limit")
    return json.loads(data)

def read_queue(local=False):
    if SITE["snapshot_url"] and not local:
        return remote_json("/api/queue")
    return json.loads((RUNTIME/"queue.json").read_text())

def read_status(local=False):
    if SITE["snapshot_url"] and not local:
        result=remote_json("/api/status")
        result.update(web_port=SITE["web_port"], ssh_alias=SITE["ssh_alias"] or SITE["cluster"])
        return result
    queue=read_queue(local=True)
    try:
        path = RUNTIME / "hardware.json"
        info = path.stat()
        hardware = hardware_snapshot(path, (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size))
    except (OSError,ValueError):
        hardware=None
    now=time.time()
    return dict(queue=queue, hardware=hardware, ssh_alias=SITE["ssh_alias"] or SITE["cluster"],
                web_port=SITE["web_port"], at=now, queue_stale=not 0 <= now-queue["at"] <= 8,
                hardware_stale=not hardware or not 0 <= now-hardware["at"] <= 65 or not hardware["available"])
