"""Read site jobs from Slurm 25.11's structured controller response."""
import json
import re


TERMINAL = {"COMPLETED","CANCELLED","FAILED","TIMEOUT","NODE_FAIL","OUT_OF_MEMORY","PREEMPTED","BOOT_FAIL","DEADLINE","REVOKED"}

# scontrol's printed state gives these flags precedence over the base state.
DISPLAY_FLAGS = (
    "COMPLETING", "STAGE_OUT", "CONFIGURING", "EXPEDITING", "RESIZING",
    "REQUEUED", "REQUEUE_FED", "REQUEUE_HOLD", "SPECIAL_EXIT", "STOPPED",
    "REVOKED", "RESV_DEL_HOLD", "SIGNALING",
)


def number(field):
    if field["set"] and not field["infinite"]:
        return field["number"]
    return None


def index_list(expr):
    for part in expr.split("%")[0].split(","):
        match = re.fullmatch(r"(\d+)(?:-(\d+)(?::(\d+))?)?", part)
        if not match:
            raise ValueError("unrecognized Slurm array expression: " + part)
        lo, hi, step = int(match[1]), int(match[2] or match[1]), int(match[3] or 1)
        if step < 1 or hi < lo:
            raise ValueError("invalid native array range")
        yield from range(lo, hi + 1, step)


def rows(text):
    reply = json.loads(text)
    if reply.get("errors"):
        raise ValueError("Slurm returned an error reading job records")
    records, limits = {}, {}
    for job in reply["jobs"]:
        if not (job.get("comment") or "").startswith("as1,"):
            continue
        states = job["job_state"]
        row = dict(JobId=job["job_id"], UserId=job["user_id"], Comment=job["comment"],
                   JobState=next((flag for flag in DISPLAY_FLAGS if flag in states), states[0]),
                   QOS=job["qos"], Restarts=job["restart_cnt"], Priority=number(job["priority"]),
                   SubmitTime=number(job["submit_time"]), StartTime=number(job["start_time"]),
                   EndTime=number(job["end_time"]), Reason=job["state_reason"],
                   Dependency=job["dependency"], NodeList=job["nodes"], Gres=job.get("tres_per_node") or "")
        array = number(job["array_job_id"])
        if not array:
            records[str(row["JobId"])] = row
            continue
        row["ArrayJobId"] = array
        throttle = number(job["array_max_tasks"])
        if throttle:
            limits[array] = throttle
        task = number(job["array_task_id"])
        # Slurm retains a terminal array master after the last grouped element
        # is cancelled. It still carries the array throttle but has no task ID.
        if (row["JobId"] == array and task is None and job["array_task_string"] == ""
                and row["JobState"] in TERMINAL):
            continue
        tasks = (task,) if task is not None else index_list(job["array_task_string"])
        for idx in tasks:
            records[f"{array}_{idx}"] = row
    for row in records.values():
        if row.get("ArrayJobId") in limits:
            row["ArrayTaskThrottle"] = limits[row["ArrayJobId"]]
    return records
