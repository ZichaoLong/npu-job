#!/usr/bin/env python3
"""Single-process checkpoint example. A trainer uses the same durable-write pattern."""
import argparse
import json
import os
from pathlib import Path
import signal
import time

def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("checkpoint",type=Path)
    p=parser.parse_args().checkpoint.resolve()
    stopping=False
    def save_requested(_signum,_frame):
        nonlocal stopping
        stopping=True
    signal.signal(signal.SIGUSR1,save_requested)
    step=json.loads(p.read_text())["completed_steps"] if p.is_file() else 0
    print(f"Job {os.environ.get('SLURM_JOB_ID')} resumed at step {step}",flush=True)
    while step<10000 and not stopping:
        time.sleep(.2)
        step+=1
        if step%100==0 or stopping or step==10000:
            tmp=p.with_name(p.name+f".{os.getpid()}.tmp")
            with tmp.open("w") as out:
                json.dump({"completed_steps":step},out)
                out.flush()
                os.fsync(out.fileno())
            os.replace(tmp,p)
            parent=os.open(p.parent,os.O_DIRECTORY)
            try:os.fsync(parent)
            finally:os.close(parent)

if __name__=="__main__":main()
