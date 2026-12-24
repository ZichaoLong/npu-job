#!/usr/bin/env python3
"""Reproducible virtual-week workload, public input trace and allocation audit."""
import collections
import gzip
import json
import math
from pathlib import Path
import random
import statistics
import sys

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import argparse
from settings import SITE, validate_site

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--devices", type=int, default=8)
    args = parser.parse_args()
    SITE.update(validate_site({"node": "replay", "devices": args.devices}))

from policy import ALL, DEVICE_COUNT, GUARANTEE, Job, Policy, ids

END=168*3600


def trace(seed):
    rng=random.Random(seed)
    result=[]
    for day in range(7):
        for hour in range(24):
            number=(int(hour%2==0) if day>=5 or hour<8 else (6 if 10<=hour<18 else 2))
            if day in (2,4,5) and hour==16:
                number+=12
            for _ in range(number):
                second=(day*24+hour)*3600+rng.randrange(3600)
                uid=rng.randrange(8)
                base=1 if uid<2 else 2 if uid<5 else 3
                tier=2 if base==1 and rng.random()<0.3 else base
                mode="wait" if tier==1 and rng.random()<0.5 else "preempt"
                bands = [(a, min(b, DEVICE_COUNT), weight) for a, b, weight in
                         ((1, 2, 40), (3, 4, 30), (5, 8, 20), (9, DEVICE_COUNT, 10)) if a <= DEVICE_COUNT]
                a, b, _ = rng.choices(bands, weights=[band[2] for band in bands])[0]
                n=rng.randint(a,b)
                fixed=sum(1<<i for i in rng.sample(range(DEVICE_COUNT),n)) if rng.random()<0.3 else 0
                inter=rng.random()<0.2
                work=rng.choice([300,900,1800,2700] if inter else [400,1100,2300,7200,44000])
                hard=3600 if inter else rng.choice([-1,-1,2400,7200,48000])
                if inter and tier == 1:
                    # Preserve the arrival stream across policies and exercise both long and unlimited runs.
                    hard = -1 if second % 2 else 7200
                    work *= 4
                result.append(dict(at=second,uid=uid,tier=tier,mode=mode,n=n,fixed=fixed,
                                   interactive=inter,work=work,hard=hard,backfill=rng.random()>=0.2,
                                   save=rng.choice([0,5,20,120,165])))
    result=sorted(result,key=lambda r:r["at"])
    for seq,row in enumerate(result,1):
        row["eligible_at"]=row["at"]+(900 if seq%23==0 else 0)
        row["dependency"]=seq-1 if seq>1 and seq%37==0 else None
        row["cancel_at"]=row["at"]+1200 if seq%31==0 else None
    return result


def write_lines(path,records):
    with gzip.open(path,"wt",encoding="utf-8") as file:
        for row in records:
            file.write(json.dumps(row,separators=(",",":"))+"\n")


def quantiles(xs):
    if not xs: return dict(n=0)
    xs=sorted(xs)
    return dict(n=len(xs),p50_s=statistics.median(xs),p95_s=xs[math.ceil(.95*len(xs))-1],max_s=xs[-1])


def simulate(seed,destination):
    inputs=trace(seed)
    write_lines(destination/f"week-{seed}-requests.jsonl.gz",inputs)
    p=Policy()
    events=[]
    waiting=collections.defaultdict(list)
    recovery=collections.defaultdict(list)
    history=collections.defaultdict(list)
    first=set()
    gain=collections.Counter()
    idle=collections.Counter()
    resumes={}
    large_windows={}
    interruptions=collections.defaultdict(collections.Counter)
    by_id={}
    expected_held=collections.Counter()
    ending={}
    used=collections.Counter()
    next_request=0
    seq=0
    while p.now<END:
        while next_request<len(inputs) and inputs[next_request]["at"]<=p.now:
            r=inputs[next_request]; next_request+=1; seq+=1
            j=Job(str(seq),r["uid"],r["tier"],r["n"],p.now,r["fixed"],r["mode"],
                  r["interactive"],r["backfill"],r["hard"])
            try: p.submit(j)
            except ValueError as exc:
                events.append([p.now,"reject32" if "32 unfinished" in str(exc) else "reject_interactive",j.key]); continue
            j.eligible=(r["eligible_at"]<=p.now and str(r["dependency"]) not in p.jobs)
            by_id[j.key]=r
            if j.n>=8:
                large_windows[j.key]=dict(tier=j.tier,cards=j.n,specified=ids(j.fixed),submitted_s=p.now,
                                          observed_s=None,device_window_s=None,first_start_s=None)
            events.append([p.now,"submit",j.key,j.eligible])
        for j in list(p.jobs.values()):
            r=by_id[j.key]
            if r["cancel_at"] is not None and r["cancel_at"]<=p.now:
                events.append([p.now,"cancel",j.key,j.mask,j.held])
                ending.pop(j.key,None); resumes.pop(j.key,None)
                p.release(j,False)
            elif j.state in ("pending","restore"):
                eligible=r["eligible_at"]<=p.now and str(r["dependency"]) not in p.jobs
                if eligible!=j.eligible:
                    events.append([p.now,"eligible",j.key,eligible])
                j.eligible=eligible
        for j in list(p.running()):
            if j.held+1e-7>=by_id[j.key]["work"] or j.budget()<=1e-7:
                events.append([p.now,"done",j.key,j.mask,j.held])
                ending.pop(j.key,None)
                p.release(j,False)
            elif j.key in ending and ending[j.key]<=p.now:
                events.append([p.now,"return",j.key,j.mask,j.remaining,j.held])
                resumes[j.key]=p.now
                ending.pop(j.key)
                p.release(j,True)
        for victim in p.running():
            if victim.state!="saving":
                continue
            owner=p.jobs.get(victim.reason)
            if owner and owner.eligible and owner.intent & victim.mask:
                continue
            events.append([p.now,"withdraw",victim.key,victim.reason])
            ending.pop(victim.key,None)
            victim.state,victim.deadline,victim.reason="running",-1,""
        # Match the user's queue view: the first eligible snapshot considers the
        # held devices at that instant. Later arrivals and releases can change it.
        for j in p.jobs.values():
            window=large_windows.get(j.key)
            if window is not None and window["observed_s"] is None and j.eligible:
                mask,at=p.reservation(j,ALL & ~p.offline)
                window.update(observed_s=p.now,target=ids(mask),device_window_s=at if math.isfinite(at) else None)
        for _ in range(150):
            decision=p.decide()
            if not decision: break
            op,j,mask,victims=decision
            if op=="finish":
                p.release(j,False); continue
            if op=="reclaim":
                assert victims and j.mode!="wait" and all(v.tier>=j.tier and v.tier!=1 for v in victims)
                assert all(v.tier>j.tier or v.loan or v.remaining<=1e-7 for v in victims)
                j.intent=mask
                for v in victims:
                    reason=("backfill" if v.loan else "higher_tier_with_guarantee" if v.remaining>0 else
                            "higher_tier_after_guarantee" if j.tier<v.tier else "same_tier_after_guarantee")
                    interruptions[v.key][reason]+=1
                    p.request_return(v,j.key)
                    ending[v.key]=min(v.deadline,p.now+max(.001,by_id[v.key]["save"]))
                    events.append([p.now,"notice",v.key,j.key,v.remaining,v.mask])
                continue
            klass=f't{j.tier}/'+("1-2" if j.n<=2 else "3-4" if j.n<=4 else "5-8" if j.n<=8 else "9+")
            klass+=("/fixed" if j.fixed else "/any")
            if j.key not in first:
                waiting[klass].append(p.now-j.submitted); first.add(j.key)
                if j.key in large_windows:
                    large_windows[j.key].update(first_start_s=p.now,actual_devices=ids(mask),first_mode=op)
            if j.key in resumes:
                recovery[klass].append(p.now-resumes.pop(j.key))
            scoring=dict(zip(("W","U","C"),p.score_parts(j)))
            scoring["S"]=p.score(j)
            if op=="loan": scoring["windows"]=j.loan_windows
            if j.pending_deferrals:
                scoring["displaced"] = list(j.pending_deferrals)
            p.allocate(j,mask,op=="loan")
            j.intent=0
            events.append([p.now,op,j.key,mask,j.remaining,j.held,scoring])
        else:
            raise RuntimeError(("decision loop",p.now,events[-10:]))
        running=p.running()
        heldmask=0; peruser=collections.Counter(); cards=collections.Counter()
        for j in running:
            assert j.mask and j.mask&heldmask==0 and len(ids(j.mask))==j.n
            assert (not j.fixed or j.fixed==j.mask) and j.held<=j.hard+1e-6 if j.hard>=0 else (not j.fixed or j.fixed==j.mask)
            heldmask|=j.mask; peruser[j.uid]+=1; cards[j.uid]+=j.n
        assert all(n<=8 for n in peruser.values())
        assert all(n == 1 for n in collections.Counter(j.uid for j in p.jobs.values() if j.owns_round()).values())
        assert all(n<=4 for n in collections.Counter(p.jobs[k].uid for k in p.aging()).values())
        next_times=[END]
        if next_request<len(inputs): next_times.append(inputs[next_request]["at"])
        next_times.extend(ending.values())
        for job in p.jobs.values():
            r=by_id[job.key]
            next_times.append(r["eligible_at"])
            if r["cancel_at"] is not None: next_times.append(r["cancel_at"])
        for j in running:
            next_times.append(p.now+min(j.budget(),by_id[j.key]["work"]-j.held))
            if j.remaining>1e-7 and not j.loan: next_times.append(p.now+j.remaining)
        # A regular scheduling tick captures crossing ordinary queue scores.
        next_times.append(p.now+60)
        next_time=min(t for t in next_times if t>p.now+1e-8)
        delta=next_time-p.now
        for j in running:
            expected_held[j.key]+=delta
            state="saving" if j.state=="saving" else "backfill" if j.loan else "tier1" if j.tier==1 else "protected" if j.remaining>0 else "extension"
            gain[state]+=delta*j.n
        waiters=[j for j in p.jobs.values() if j.state in ("pending","restore")]
        eligible=[j for j in waiters if j.eligible]
        if not waiters: cause="no_queued_demand"
        elif not eligible: cause="held_or_dependency"
        elif all(peruser[j.uid]>=8 for j in eligible): cause="personal_limit"
        elif all(j.fixed for j in eligible): cause="specified_ids"
        else: cause="set_or_prior_reservation"
        idle[cause]+=delta*(DEVICE_COUNT-len(ids(heldmask)))
        for uid,n in cards.items():
            history[uid].append((p.now,next_time,n))
        p.advance(next_time)
        for j in running: assert abs(expected_held[j.key]-j.held)<1e-5
    # Independent integration of card intervals, each weighted at its original time.
    half=43200; rate=math.log(2)/half
    for uid,segments in history.items():
        u=sum(n*(2**(-(END-b)/half)-2**(-(END-a)/half))/(3600*rate) for a,b,n in segments)
        assert abs(p.usage[uid]-u)<1e-7,(p.usage[uid],u)
    assert abs(sum(gain.values())+sum(idle.values())-DEVICE_COUNT*END)<1e-4
    write_lines(destination/f"week-{seed}-events.jsonl.gz",events)
    supplemental=dict(seed=seed,week_seconds=END,large_requests=large_windows,interruptions=interruptions)
    with gzip.open(destination/f"week-{seed}-windows.json.gz","wt",encoding="utf-8") as file:
        json.dump(supplemental,file,ensure_ascii=False,separators=(",",":"))
    return dict(seed=seed,requests=len(inputs),counts=dict(collections.Counter(e[1] for e in events)),
        allocated_card_hours={k:round(v/3600,3) for k,v in gain.items()},
        idle_card_hours={k:round(v/3600,3) for k,v in idle.items()},devices=DEVICE_COUNT,total_card_hours=DEVICE_COUNT*END/3600,
        first_wait={k:quantiles(v) for k,v in waiting.items()},recovery={k:quantiles(v) for k,v in recovery.items()},
        pending_at_end=[dict(key=j.key,tier=j.tier,n=j.n,wait_s=END-j.entered,reason=j.wait_reason)
                        for j in p.jobs.values() if j.state in ("pending","restore")])


if __name__=="__main__":
    destination=args.output; destination.mkdir(parents=True,exist_ok=True)
    reports=[simulate(seed,destination) for seed in (20261207,20261208,20261209)]
    (destination/"week-summary.json").write_text(json.dumps(reports,ensure_ascii=False,indent=2))
    for r in reports: print(r["seed"],r["requests"],r["counts"],r["allocated_card_hours"])
