import json
import os
import contextlib
import fcntl
from pathlib import Path
import tempfile
from settings import SITE

BASE = Path("/var/lib/npu-job-scheduler")
RUN = Path("/run/npu-job-scheduler")
BIN = Path(SITE["client_bin"])
POLICY_VERSION = "1.0.0"

@contextlib.contextmanager
def dispatch_lock():
    with (BASE/"private"/"dispatch.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield

def publish(path,text,mode=0o644):
    fd,tmp = tempfile.mkstemp(dir=path.parent, prefix=".next-")
    try:
        with os.fdopen(fd,"w") as f:
            f.write(text)
            os.fchmod(f.fileno(),mode)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp,path)
        directory=os.open(path.parent,os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


