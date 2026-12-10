"""Recompute holdings, cumulative budgets and score components without the scheduler."""
import collections
import gzip
import json
import math
from pathlib import Path
import sys

def audit(root,seed):
    def read(kind):
        with gzip.open(root/f"week-{seed}-{kind}.jsonl.gz","rt") as f:return [json.loads(s) for s in f]
    requests={str(i):r for i,r in enumerate(read("requests"),1)}
    events=read("events")
    current={};usage=collections.defaultdict(float);elapsed=collections.defaultdict(float)
    notices={};cuts=collections.Counter();tot=0;last=0
    deferrals=collections.defaultdict(list)
    live={};ages=collections.defaultdict(float)
    declared_eligibility=any(event[1]=="submit" and len(event)>3 for event in events)
    count=lambda mask:bin(mask).count('1')
    def advance(stamp):
        nonlocal last,tot
        used=collections.Counter()
        for k,m in current.items():used[requests[k]["uid"]]+=count(m);elapsed[k]+=stamp-last
        waiting=collections.Counter()
        for k,r in sorted(live.items(),key=lambda item:(item[1]["entered"],int(item[0]))):
            uid=requests[k]["uid"]
            if (r["state"]=="pending" or (r["state"]=="running" and r["loan"] and not r["award"])) and r["eligible"] and waiting[uid]<4:
                ages[k]+=stamp-last
                waiting[uid]+=1
        tot+=sum(used.values())*(stamp-last)/3600
        decay=2**(-(stamp-last)/43200)
        for u in set(usage)|set(used):usage[u]=usage[u]*decay+used[u]*(1-decay)*12/math.log(2)
        last=stamp
    for at,kind,k,*v in events:
        advance(at)
        if kind=="submit":
            live[k]=dict(entered=at,state="pending",eligible=v[0] if v else True,loan=False,award=False)
        elif kind=="eligible":
            live[k]["eligible"]=v[0]
        elif kind in ("start","loan","promote"):
            mask,guarantee,held,score=v;req=requests[k]
            assert count(mask)==req["n"] and (not req["fixed"] or mask==req["fixed"])
            assert all(not(m&mask) for other,m in current.items() if other!=k)
            assert (k in current)==(kind=="promote")
            assert abs(held-elapsed[k])<.0001
            u=req["uid"]
            assert abs(score["U"]-usage[u])<1e-6
            assert score["C"]==sum(count(m) for key,m in current.items() if requests[key]["uid"]==u)
            if declared_eligibility:
                assert abs(score["W"]-ages[k]/3600)<1e-8,(k,score["W"],ages[k]/3600)
            assert abs(score["S"]-(score["W"]+6/(1+score["U"]/16)-score["C"]/8))<1e-8
            for item in score.get("displaced",[]):
                script=item["job"]
                assert kind=="start" and req["interactive"] and not requests[script]["interactive"]
                assert requests[script]["tier"]==req["tier"] and item["uid"]==requests[script]["uid"]
                history=deferrals[script]
                assert len(history)<3
                assert sum(uid==u and tick>at-86400 for uid,tick in history)<2
                history.append((u,at))
            current[k]=mask;notices.pop(k,None)
            live[k].update(state="running",loan=kind=="loan",award=live[k]["award"] or kind!="loan")
        elif kind in ("done","return","cancel"):
            if k in current:
                assert current.pop(k)==v[0]
                assert abs(v[-1]-elapsed[k])<.001
            notices.pop(k,None)
            hard=requests[k]["hard"]
            assert hard<0 or elapsed[k]<=hard+.001
            if kind!="return" or requests[k]["interactive"] or (hard>=0 and elapsed[k]>=hard-1e-8):
                live.pop(k,None)
            elif v[1]>0 and live[k]["award"]:
                live[k]["state"]="restore"
            else:
                if not live[k]["loan"]:
                    live[k]["entered"]=at
                    ages[k]=0
                live[k].update(state="pending",award=False)
        elif kind=="withdraw":
            notices.pop(k,None)
        elif kind=="notice":
            peer,remaining,mask=v;assert k not in notices and current[k]==mask
            assert requests[peer]["tier"]<=requests[k]["tier"] and requests[k]["tier"]!=1
            notices[k]=at;cuts[k]+=1
    advance(168*3600)
    return dict(seed=seed,events=len(events),allocated_card_hours=round(tot,3),
                max_cuts_one_job=max(cuts.values(),default=0),independent_W=declared_eligibility,confirmed_deferrals=sum(map(len,deferrals.values())))

if __name__=="__main__":
    root=Path(sys.argv[1])
    summary=json.loads((root/"week-summary.json").read_text())
    out=[]
    for s in summary:
        r=audit(root,s["seed"])
        assert abs(r["allocated_card_hours"]-sum(s["allocated_card_hours"].values()))<.01
        assert abs(r["allocated_card_hours"]+sum(s["idle_card_hours"].values())-s["total_card_hours"])<.01
        assert s["total_card_hours"] == s["devices"] * 168
        out.append(r)
    (root/"week-audit.json").write_text(json.dumps(out,indent=2))
    print(out)
