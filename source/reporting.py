"""Summarize measured queue snapshots without attributing unobserved history."""
from collections import Counter, defaultdict
import json
import math
import statistics
from settings import SITE
from policy import TERMINAL_TARGET, qos_name

HEARTBEAT_SECONDS = 60


def size_group(tier, n, specified, qos=None):
    size = "1-2" if n <= 2 else "3-4" if n <= 4 else "5-8" if n <= 8 else "9+"
    return (qos or f"tier{tier}") + f"/{size}/" + ("fixed" if specified else "any")


def observe(policy):
    running = policy.running()
    pending = [j for j in policy.jobs.values() if j.state in ("pending", "restore")]
    ready = [j for j in pending if j.eligible and j.awaiting_generation < 0]
    ready_keys = {j.key for j in ready}
    running_keys = {j.key for j in running}
    grouped = defaultdict(Counter)
    reservations = {}
    for job in policy.jobs.values():
        group = grouped[size_group(job.tier,job.n,job.fixed,qos_name(job.tier,job.mode))]
        if job.key in ready_keys:
            group["restore" if job.state == "restore" else "waiting"] += 1
        if job.state == "starting":
            group["starting_devices"] += job.n
        elif job.key in running_keys and job.loan:
            group["loan_devices"] += job.n
        if job.reserved_mask or job.intent:
            reservations[job.key] = [job.reserved_mask, job.intent, round(job.window) if job.window >= 0 else None]
    idle = Counter()
    for device in range(SITE["devices"]):
        bit = 1 << device
        if any(j.state == "starting" and j.mask & bit for j in running):
            reason = "awaiting_node"
        elif any(j.mask & bit for j in running):
            continue
        elif policy.offline & bit:
            reason = "drained"
        elif policy.frozen:
            reason = "paused"
        elif any(j.intent & bit for j in ready):
            reason = "handoff"
        elif any(j.reserved_mask & bit for j in ready):
            reason = "held_for_whole_set"
        elif not pending:
            reason = "no_demand"
        elif not ready:
            reason = "no_eligible_job"
        elif all("名额" in j.wait_reason or "上限" in j.wait_reason for j in ready):
            reason = "personal_or_array_limit"
        elif all(j.fixed and not j.fixed & bit for j in ready):
            reason = "outside_requested_ids"
        else:
            reason = "other_waiting_conditions"
        idle[reason] += 1
    return dict(groups=dict(grouped), idle=dict(idle), reservations=reservations)


def distribution(values):
    if not values:
        return {"n": 0}
    ordered = sorted(values)
    return dict(n=len(values), median_s=statistics.median(ordered),
                p95_s=ordered[math.ceil(.95 * len(values)) - 1], max_s=ordered[-1])


def loan_hours(db, start, end, grouped):
    """Use node times, including receipts posted after the report's end."""
    meta, opened = {}, {}
    def close(key, until, exact):
        if key not in opened:
            return
        since, n, group, confirmed = opened.pop(key)
        seconds = max(0, min(end, until) - max(start, since))
        if seconds:
            metric = "loan_devices_hours" if exact and confirmed else "estimated_loan_device_hours"
            grouped[group][metric] += n * seconds / 3600
    for at,kind,key,text in db.execute("""SELECT at,kind,job,data FROM event
            WHERE kind IN ('submit','start','release','promote') ORDER BY seq"""):
        data=json.loads(text)
        if kind=="submit":
            close(key,at,False)
            meta[key]=data
        elif kind=="start":
            accepted=data.get("actual_start",at)
            close(key,accepted,False)
            if data.get("loan") and key in meta:
                details=meta[key]
                group=size_group(data.get("tier",details["tier"]),details["n"],details["mask"],
                                 data.get("qos",details.get("qos")))
                opened[key]=(accepted,details["n"],group,"actual_start" in data)
        elif kind=="promote":
            close(key,at,True)
        elif kind=="release":
            receipt=data.get("receipt_end")
            close(key,at if receipt is None else receipt,receipt is not None)
    if opened:
        # A stopped controller cannot attest current usage beyond its last observation.
        last=db.execute("SELECT MAX(at) FROM event WHERE kind='observation'").fetchone()[0]
        if last is not None:
            for key in list(opened):
                close(key,min(last,end),True)


def summarize(db, start, end):
    grouped = defaultdict(Counter)
    idle = Counter()
    sampled = 0
    snapshots = db.execute(
        "SELECT at,data FROM event WHERE kind='observation' AND at>=? AND at<=? ORDER BY at,seq",
        (start - 2*HEARTBEAT_SECONDS, end))
    previous = None
    def integrate(previous, until):
        if previous is None:
            return 0
        at, data = previous
        duration = max(0, min(end, until, at+2*HEARTBEAT_SECONDS) - max(at, start))
        if not duration:
            return 0
        hours = duration / 3600
        for group, counters in data["groups"].items():
            for kind, n in counters.items():
                metric = "sampled_loan_device_hours" if kind=="loan_devices" else kind+"_hours"
                grouped[group][metric] += n * hours
        for reason, n in data["idle"].items():
            idle[reason] += n * hours
        return duration
    for at, text in snapshots:
        sampled += integrate(previous, at)
        previous = at, json.loads(text)
    sampled += integrate(previous, end)
    loan_hours(db, start, end, grouped)
    submitted = {}
    experience = defaultdict(Counter)
    preference_events = []
    formal = set()
    terminal = {}
    formal_waits = defaultdict(list)
    def experience_group(meta):
        return size_group(meta["tier"],meta["n"],meta["mask"],meta["qos"])
    first = set()
    restore_at = {}
    recalls = {}
    withdrawn = {}
    waits, restores = defaultdict(list), defaultdict(list)
    interruptions = Counter()
    # Read prior submissions too: jobs may enter or restore across the report boundary.
    query = """SELECT at,kind,job,data FROM event
               WHERE kind IN ('submit','start','requeue','notice','transfer_notice','withdraw_notice',
                              'control','release','promote','terminal_ready','interactive_preference') AND at<=? ORDER BY at,seq"""
    for at, kind, key, text in db.execute(query, (end,)):
        data = json.loads(text)
        if kind == "submit":
            submitted[key] = (at, data)
            continue
        if key not in submitted:
            continue
        entry, meta = submitted[key]
        group = size_group(data.get("tier", meta["tier"]), meta["n"], meta["mask"],data.get("qos",meta.get("qos")))
        if "qos" in meta:
            cohort = experience_group(meta)
            if kind == "terminal_ready":
                terminal[key] = at
            if (not meta["interactive"] and key not in formal and
                    (kind == "promote" or (kind == "start" and not data.get("loan")))):
                formal.add(key)
                first_formal = data.get("actual_start", at)
                if start <= first_formal <= end:
                    formal_waits[cohort].append(max(0, first_formal-meta["submitted"]))
            if kind == "interactive_preference" and start <= data.get("actual_start", at) <= end:
                affected = data["displaced"]
                experience[cohort]["expedited_starts"] += 1
                experience[cohort]["scripts_deferred"] += len(affected)
                people = len({v["uid"] for v in affected})
                experience[cohort]["script_users_deferred"] += people
                preference_events.append(dict(at=data["actual_start"], job=key, qos=meta["qos"],
                                              scripts=[v["job"] for v in affected], users=people))
                experience[cohort]["max_users_per_start"] = max(experience[cohort]["max_users_per_start"], people)
        if kind == "requeue":
            if data.get("state") == "restore":
                restore_at.setdefault(key, at)
            else:
                restore_at.pop(key, None)
        if kind == "promote" or (kind == "start" and not data.get("loan")):
            if key in restore_at:
                waited = max(0, at - restore_at.pop(key))
                if at >= start:
                    restores[group].append(waited)
        if kind == "start" and key not in first:
            first.add(key)
            if at >= start:
                waits[group].append(max(0, at-entry))
        if kind in ("notice", "transfer_notice"):
            withdrawn.pop(key, None)
            if data.get("request") not in ("hard", "cancel"):
                recalls[key] = group
                if kind == "notice" and at >= start:
                    grouped[group]["save_notices"] += 1
        elif kind == "withdraw_notice":
            affected = recalls.pop(key, None)
            if affected:
                withdrawn[key] = (affected, data["deadline"])
        elif kind == "control" and data.get("action") == "cancel":
            recalls.pop(key, None)
            withdrawn.pop(key, None)
        elif kind == "release":
            affected = recalls.pop(key, None)
            previous_notice = withdrawn.pop(key, None)
            released = data.get("receipt_end") or at
            # A payload can finish checkpointing and requeue after withdrawal.
            if not affected and previous_notice and data.get("again") and released <= previous_notice[1]:
                affected = previous_notice[0]
            if affected and start <= released <= end and data.get("status") != "TIMEOUT":
                interruptions[key] += 1
                grouped[affected]["interruptions"] += 1
    for group in set(waits) | set(restores):
        grouped[group]["first_wait"] = distribution(waits[group])
        grouped[group]["restore_wait"] = distribution(restores[group])
    for key, (entry, meta) in submitted.items():
        if "qos" not in meta or not meta["interactive"] or not start <= meta["submitted"] <= end:
            continue
        row = experience[experience_group(meta)]
        row["interactive_submitted"] += 1
        if meta["submitted"] + TERMINAL_TARGET <= end:
            row["interactive_observed_10m"] += 1
            if key in terminal and terminal[key]-meta["submitted"] <= TERMINAL_TARGET:
                row["terminal_within_10m"] += 1
            if key not in terminal:
                row["no_prompt_observed"] += 1
    for cohort, waits_for_cards in formal_waits.items():
        experience[cohort]["first_formal_wait"] = distribution(waits_for_cards)
    for row in experience.values():
        n = row["interactive_observed_10m"]
        row["terminal_within_10m_fraction"] = row["terminal_within_10m"]/n if n else None
    return dict(start=start, end=end, experience=dict(experience), preference_events=preference_events, observed_s=round(sampled,3),
                unobserved_s=round(max(0,end-start-sampled),3), groups=dict(grouped),
                idle_device_hours=idle, repeated_interruptions={k:n for k,n in interruptions.items() if n>1})


def run_history(db, key):
    """Project actual node starts, never dispatch retries or in-place promotions."""
    owner, submitted, restarts, status = None, None, 0, None
    runs = []
    for at, kind, text in db.execute(
            "SELECT at,kind,data FROM event WHERE job=? AND kind IN "
            "('submit','start','release','dispatch','requeue_ack','memory_stop') ORDER BY seq", (key,)):
        data = json.loads(text)
        if kind == "submit":
            owner, submitted = data.get("uid"), data.get("submitted", at)
            runs, restarts, status = [], 0, None
        elif kind in ("dispatch", "requeue_ack"):
            restarts = int(data.get("generation", restarts))
        elif kind == "start":
            runs.append(dict(number=len(runs)+1, mask=data["mask"], start=data.get("actual_start", at),
                             end=None, reason="运行中"))
        elif kind == "memory_stop" and runs:
            runs[-1]["reason"] = "主存保护终止"
        elif kind == "release":
            restarts = int(data.get("confirmed", restarts))
            status = data.get("status")
            if runs and runs[-1]["end"] is None:
                run = runs[-1]
                run["end"] = data.get("receipt_end") or at
                if run["reason"] == "运行中":
                    run["reason"] = data.get("cause") or ("交还设备" if data.get("again") else {
                        "COMPLETED":"完成", "CANCELLED":"已取消", "TIMEOUT":"到达时限",
                        "FAILED":"执行失败"}.get(status, status or "结束"))
    return dict(uid=owner, submitted=submitted, requeues=restarts, runs=runs, last_status=status)
