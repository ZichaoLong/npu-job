#!/usr/bin/python3
"""Reconcile authoritative site grants with the single-node Slurm controller."""
import fcntl
import json
import math
import os
from pathlib import Path
import pwd
import re
import sqlite3
import subprocess
import sys
import socket
import struct
import time

from policy import QOS, ALL, GUARANTEE, GRACE_SECONDS, MAX_JOBS, MAX_RUNNING, START_REVIEW_SECONDS, OCCUPIED, Job, Policy, ids, public_rules, qos_name

from native_jobs import TERMINAL, rows
from settings import SITE, current_epoch
import access
from common import BASE, BIN, POLICY_VERSION, RUN, dispatch_lock, publish
import node
import reporting


def cmd(program,*args):
    p = subprocess.run([str(BIN/program),*map(str,args)], text=True, capture_output=True, timeout=12,
                       env=dict(os.environ, LC_ALL="C", SLURM_BITSTR_LEN="0", SLURM_CONF="/etc/slurm/slurm.conf"))
    if p.returncode:
        raise RuntimeError(f"{program} {' '.join(map(str,args))}: {p.stderr.strip()}")
    return p.stdout


def fields(line):
    return dict(re.findall(r"(?:^| )([A-Za-z][A-Za-z0-9_:/]*)=([^ ]*)",line))


def authorized(uid):
    try:
        t,e,o=(BASE/"admission"/f"user-{uid}").read_text().split()
        return int(t),bool(int(e)),bool(int(o))
    except FileNotFoundError:
        return 0,False,False


def qos(j):
    return qos_name(j.tier,j.mode)

def entitled(base, elevated, tier):
    return base in (1, 2, 3) and tier in (1, 2, 3) and (tier >= base or elevated)


class Service:
    def __init__(self):
        self.lock=(BASE/"private"/"controller.lock").open("a")
        fcntl.flock(self.lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        self.db=sqlite3.connect(BASE/"private"/"jobs.sqlite",timeout=10)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("CREATE TABLE IF NOT EXISTS state (id INTEGER PRIMARY KEY, data TEXT NOT NULL)")
        self.db.execute("CREATE TABLE IF NOT EXISTS event (seq INTEGER PRIMARY KEY, at REAL, kind TEXT, job TEXT, data TEXT)")
        self.db.execute("CREATE INDEX IF NOT EXISTS job_outcomes ON event(job,seq) WHERE kind IN ('memory_stop','start')")
        saved=self.db.execute("SELECT data FROM state WHERE id=1").fetchone()
        self.db.execute("CREATE INDEX IF NOT EXISTS job_events ON event(job,seq)")
        self.histories = {}
        self.epoch = current_epoch()
        self.p=Policy.load(json.loads(saved[0])) if saved else Policy(time.time())
        self.events=[]
        self.observation = None
        self.observed_at = 0
        self.release_checks={}
        self.healthy_until=0
        self.node_ready=True
        self.block_reason=""
        self.sock=socket.socket(socket.AF_UNIX,socket.SOCK_SEQPACKET)
        endpoint=RUN/"control.sock"
        endpoint.unlink(missing_ok=True)
        self.sock.bind(str(endpoint))
        os.chmod(endpoint,0o666)
        self.sock.listen(12)
        self.sock.setblocking(False)

    def pressure_stop(self, action, native):
        _, gen, attempt, sluid, uid, mask, used, base, deadline = action.split("/")
        j = next((x for x in self.p.running() if str(x.native) == native), None)
        if (j is None or j.state != "running" or j.reason or
                (j.restarts, j.attempt, j.uid, j.mask) != tuple(map(int,(gen,attempt,uid,mask)))):
            raise ValueError("stale memory request")
        # Serialize with Prolog and the final allocation release. Never act on
        # a JobID alone. Record a terminal cancel before signalling user tasks.
        with (node.NODE/"allocation.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            ident = node.stamp(j.native, j.restarts)
            item = json.loads((node.NODE/"active"/ident).read_text())
            if ((item["uid"],item["mask"],item["attempt"],item["sluid"],item["boot"]) !=
                    (j.uid,j.mask,j.attempt,sluid,node.boot()) or (node.NODE/"released"/ident).exists()
                    or time.monotonic() > int(deadline) or int(used) < int(base)):
                raise ValueError("allocation has changed")
            j.reason = "cancel"
            self.log("memory_stop",j,uid=j.uid,used_mib=int(used),base_mib=int(base),
                     native=j.native,gen=j.restarts,sluid=sluid)
            self.save()
            node.terminate(item)
        cmd("scancel",j.key)

    def controls(self):
        for _ in range(12):
            try:
                connection,_=self.sock.accept()
            except BlockingIOError:
                return
            with connection:
                connection.settimeout(.1)
                try:
                    pid,uid,_=struct.unpack("3i",connection.getsockopt(socket.SOL_SOCKET,socket.SO_PEERCRED,12))
                    action,key=connection.recv(128).decode("ascii").split()
                    if (action, key) == ("access", "self"):
                        tier, elevated, opened = authorized(uid)
                        allowed = [q for q, (level, _) in QOS.items() if opened and entitled(tier, elevated, level)]
                        enabled = access.scheduled() and not access.GATE.exists()
                        connection.send(json.dumps(dict(submission="allowed" if opened and enabled else "denied",
                                                        submission_enabled=bool(opened), access_mode=access.marker(),
                                                        direct_device_access=access.own_access(uid),
                                                        default_qos="standard", allowed_qos=allowed)).encode())
                        continue
                    if action.startswith("pressure/") and uid == 0:
                        self.pressure_stop(action,key)
                        connection.send(b"OK")
                        continue
                    if action.startswith("history/"):
                        offset = int(action.split("/")[1])
                        if offset < 0 or not re.fullmatch(r"[0-9]+(?:_[0-9]+)?", key):
                            raise ValueError("invalid history request")
                        info = self.history(key)
                        if info["uid"] is None or uid not in (0, info["uid"]):
                            connection.send(b"{}")
                        else:
                            chunk = info["runs"][offset:offset+64]
                            connection.send(json.dumps(dict(info, runs=chunk, epoch=self.epoch,
                                total=len(info["runs"])), ensure_ascii=False).encode())
                        continue
                    if action == "memory-info":
                        row = self.db.execute("SELECT kind, data FROM event WHERE job=? AND kind IN ('memory_stop','start') ORDER BY seq DESC LIMIT 1", (key,)).fetchone()
                        data = json.loads(row[1]) if row and row[0]=="memory_stop" else {}
                        if uid not in (0,data.get("uid")):
                            data = {}
                        connection.send(json.dumps(data).encode())
                        continue
                    j=self.p.jobs.get(key)
                    if j is None:
                        raise ValueError("未找到活动作业 "+key)
                    if uid not in (0,j.uid):
                        raise ValueError("无权操作此作业 / not your job")
                    self.p.advance(time.time())
                    response="OK"
                    if action == "prefer":
                        self.p.prefer(j)
                        owner = next((v for v in self.p.jobs.values() if v.uid == j.uid and v.owns_round()), None)
                        current = f"{owner.key}（剩余 {owner.remaining/3600:.2f}h）" if owner else "无"
                        response = f"OK 当前保障 {current} · 下轮首选 {j.key}"
                    elif action in ("hold","resume") and j.state in ("pending","restore"):
                        j.user_hold=action=="hold"
                        j.eligible=j.native_ready and not j.user_hold
                    elif action=="terminal-ready" and j.interactive and j.state in ("starting","running"):
                        if node.task_job(node.membership(pid), node.SITE) != int(j.native):
                            raise ValueError("terminal must belong to this allocation")
                        if j.terminal_ready < 0:
                            j.terminal_ready = self.p.now
                            self.log("terminal_ready", j)
                            self.save()
                        connection.send(b"OK")
                        continue
                    elif action=="cancel":
                        j.reason="cancel"
                        self.save()
                        cmd("scancel",j.key)
                    elif action=="recall" and uid==0 and j.state=="running":
                        self.p.request_return(j,"admin")
                        j.return_reason="管理员召回"
                        j.deadline, j.notice_at = -1, -1
                        self.save()
                        self.notify(j)
                    else:
                        raise ValueError("action unavailable in current state")
                    self.log("control",j,action=action)
                    self.save()
                except (KeyError,ValueError,OSError,RuntimeError) as err:
                    response="ERROR "+str(err)
                try:
                    connection.send(response.encode()[:512])
                except OSError:
                    pass

    def log(self,kind,j,**data):
        data["policy_version"]=POLICY_VERSION
        data.setdefault("tier",j.tier)
        data.setdefault("qos",qos(j))
        self.events.append((self.p.now,kind,j.key,json.dumps(data,sort_keys=True)))

    def history(self, key):
        if key in self.histories:
            return self.histories[key]
        value = reporting.run_history(self.db, key)
        if key in self.p.jobs:
            self.histories[key] = value
        return value

    def save(self):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO state(id,data) VALUES(1,?)",(json.dumps(self.p.dump()),))
            self.db.executemany("INSERT INTO event(at,kind,job,data) VALUES(?,?,?,?)",self.events)
        for _, _, key, _ in self.events:
            getattr(self, "histories", {}).pop(key, None)
        self.events.clear()

    def grant(self,j,expires):
        publish(BASE/"grants"/str(j.native),f"{j.uid} {j.restarts} {j.mask:x} {int(expires)} {j.attempt}\n")

    def ungrant(self,j):
        if j.native:
            (BASE/"grants"/str(j.native)).unlink(missing_ok=True)

    def start(self,j,mask,loan):
        with dispatch_lock():
            if not access.scheduled() or self.downgrade(j) or (not loan and self.p.round_blocker(j)):
                j.pending_deferrals = []
                return
            self.dispatch(j,mask,loan)

    def downgrade(self, j):
        base,elevated,_=authorized(j.uid)
        if entitled(base,elevated,j.tier):
            return False
        if base:
            j.tier,j.mode=base,"preempt"
            j.apply_interactive_limit()
        else:
            j.eligible,j.native_ready=False,False
        j.intent=0
        j.clear_window()
        self.log("revoke",j,tier=base)
        return True

    def dispatch(self,j,mask,loan):
        # A Slurm array element receives an internal numeric ID when updated.
        gres=",".join(f"npu:id{i:02}:1" for i in ids(mask))
        limit="UNLIMITED" if math.isinf(j.budget()) else str(max(1,math.ceil(j.budget()/60)+1))
        cmd("scontrol","update","JobId="+j.key,"Gres="+gres,"TimeLimit="+limit,"QOS="+qos(j))
        d=rows(cmd("scontrol","--json","show","job",j.key))[j.key]
        j.native,j.restarts=int(d["JobId"]),int(d.get("Restarts",0))
        j.held_at_dispatch=j.held
        j.attempt += 1
        j.start_reason = ""
        j.clear_window()
        if not loan:
            j.loan_windows=[]
        j.mask,j.state,j.since,j.loan,j.intent=mask,"starting",self.p.now,loan,0
        self.log("dispatch",j,native=j.native,generation=j.restarts,attempt=j.attempt,mask=mask,loan=loan,windows=j.loan_windows,
                 latest_formal=j.last_formal_start,fit_windows=j.fit_windows)
        self.save()
        node.plan(j.native,j.restarts,j.uid,mask,j.budget(),j.attempt)
        self.grant(j,time.time()+8)
        cmd("scontrol","release",j.key)

    def check_receipt(self,j,record):
        node.check_epoch(record)
        if (record["job"],record["gen"],record["uid"],record["mask"],record.get("attempt",0))!=(
                j.native,j.restarts,j.uid,j.mask,j.attempt):
            raise RuntimeError(f"Job {j.key} node receipt disagrees with dispatch attempt {j.attempt}")

    def account_start(self,j,actual,record=None):
        if record is not None:
            self.check_receipt(j,record)
        displaced = self.p.allocate(j,j.mask,j.loan,actual)
        if displaced:
            self.log("interactive_preference",j,actual_start=actual,displaced=displaced)
        j.since=actual
        self.p.correct_interval(j,max(0,self.p.now-actual))
        self.log("start",j,mask=j.mask,loan=j.loan,actual_start=actual,remaining=j.remaining,attempt=j.attempt,
                 windows=j.loan_windows)

    def notice(self,req,victims,mask):
        with dispatch_lock():
            if not access.scheduled() or self.downgrade(req) or not req.eligible or req.reason == "cancel" or self.p.round_blocker(req):
                self.save()
                return
            holders = [j for j in self.p.running() if j is not req]
            promises = [j for j in self.p.jobs.values() if j is not req and j.intent]
            family = req.key.partition("_")[0] + "_"
            if sum(j.uid == req.uid for j in holders + promises) >= MAX_RUNNING:
                return
            if req.array_limit and "_" in req.key and sum(j.key.startswith(family) for j in holders + promises) >= req.array_limit:
                return
            if self.p.frozen or mask & self.p.offline or len(ids(mask)) != req.n:
                return
            proposal = self.p.proposal(req, mask, True)
            if not proposal or proposal[0] != mask or {v.key for v in proposal[1]} != {v.key for v in victims}:
                return
            self.issue_notices(req,victims,mask)

    def issue_notices(self,req,victims,mask):
        req.intent=mask
        for v in victims:
            self.p.request_return(v,req.key)
            kind = ("临时回填归还" if v.loan else "高档抢占保障内作业" if v.remaining > 0 else
                    "高档回收保障外作业" if req.tier < v.tier else "同档回收保障外作业")
            v.return_reason = (f"Job {req.key} 需要 Device {','.join(map(str,ids(mask)))}，{kind}，"
                               f"本轮保障外 {v.borrowed/3600:.2f} 卡时")
            if v.withdrawn_at == self.p.now and v.withdrawn_until > self.p.now and v.notified:
                v.deadline = v.withdrawn_until
                self.log("transfer_notice",v,request=req.key,reason=v.return_reason,deadline=v.deadline)
            else:
                v.deadline,v.notice_at,v.notified=-1,-1,False
                v.notice_status,v.notice_retry_at="待发送",-1
            v.withdrawn_at,v.withdrawn_until=-1,-1
        self.save()
        for v in victims:
            self.notify(v)

    def notify(self,j):
        if j.notice_retry_at > self.p.now:
            return
        # A durable stop is also a receipt if the controller crashed after
        # scancel succeeded but before its SQLite transaction committed.
        stop = node.NODE/"stops"/node.stamp(j.native,j.restarts)
        receipt = json.loads(stop.read_text()) if stop.exists() else {}
        if j.notified:
            if not receipt:
                node.save_deadline(j.native,j.restarts,j.deadline,request=j.reason,attempt=j.attempt,issued_at=j.notice_at)
            return
        if receipt.get("request") == j.reason and receipt.get("attempt") == j.attempt:
            issued, deadline = receipt["issued_at"], receipt["at"]
        else:
            if j.notice_status == "发送结果待核":
                native=rows(cmd("scontrol","--json","show","job",j.key)).get(j.key,{})
                lease=node.NODE/"active"/node.stamp(j.native,j.restarts)
                if (native.get("JobState")!="RUNNING" or native.get("Restarts")!=j.restarts or
                        native.get("JobId")!=j.native or not lease.exists()):
                    return
                owner=json.loads(lease.read_text())
                if (owner["uid"],owner["mask"],owner.get("attempt",0))!=(j.uid,j.mask,j.attempt):
                    return
            j.notice_status="发送结果待核"
            self.save()
            targets=[] if j.interactive else ["--batch"]
            try:
                cmd("scancel",*targets,"--signal=USR1",j.key)
            except (RuntimeError, OSError, subprocess.TimeoutExpired) as exc:
                j.notice_status = "发送结果待核" if isinstance(exc,subprocess.TimeoutExpired) else "未获发送成功回执"
                j.notice_retry_at = self.p.now + 3
                self.log("notice_retry",j,request=j.reason,error=str(exc)[:300])
                self.save()
                return
            issued = time.time()
            deadline = min(issued + GRACE_SECONDS, self.p.now + j.budget())
        node.save_deadline(j.native,j.restarts,deadline,request=j.reason,attempt=j.attempt,issued_at=issued)
        self.confirm_notice(j,issued,deadline)

    def confirm_notice(self,j,issued,deadline):
        j.notice_at,j.deadline,j.notified=issued,deadline,True
        j.notice_status,j.notice_retry_at="Slurm 已接受信号",-1
        self.log("notice",j,request=j.reason,deadline=deadline,remaining=j.remaining,
                 mask=j.mask,loan=j.loan,reason=j.return_reason,issued_at=issued)
        self.save()

    def withdraw_orphan_notices(self):
        for victim in self.p.running():
            if victim.state != "saving" or victim.reason in ("admin","hard","cancel"):
                continue
            requester=self.p.jobs.get(victim.reason)
            if (requester and requester.eligible and requester.reason != "cancel" and
                    requester.state in ("pending","restore") and requester.intent & victim.mask):
                continue
            stop = node.NODE/"stops"/node.stamp(victim.native,victim.restarts)
            if not victim.notified and stop.exists():
                receipt = json.loads(stop.read_text())
                if receipt.get("request")==victim.reason and receipt.get("attempt")==victim.attempt:
                    self.confirm_notice(victim,receipt["issued_at"],receipt["at"])
            if not node.withdraw_deadline(victim.native,victim.restarts):
                continue
            self.log("withdraw_notice",victim,request=victim.reason,deadline=victim.deadline)
            victim.withdrawn_at,victim.withdrawn_until=self.p.now,victim.deadline
            victim.state,victim.reason,victim.deadline="running","",-1
            victim.return_reason=""
            victim.notice_status,victim.notice_retry_at="",-1

    def pending_start(self,j,d):
        state_reason = d.get("Reason") or "None"
        grant_path = BASE/"grants"/str(j.native)
        with dispatch_lock():
            base,elevated,_=authorized(j.uid)
            maintenance = not entitled(base,elevated,j.tier) or self.p.frozen or self.p.offline & j.mask
            plan_path = node.NODE/"plans"/node.stamp(j.native,j.restarts)
            saved_plan = json.loads(plan_path.read_text()) if plan_path.exists() else {}
            rescinded = saved_plan.get("withdrawn") and saved_plan.get("attempt",0) == j.attempt
            stalled = self.p.now-j.since >= START_REVIEW_SECONDS and state_reason == j.start_reason
            j.start_reason = state_reason
            if maintenance or stalled or rescinded:
                latest=rows(cmd("scontrol","--json","show","job",j.key)).get(j.key,{})
                if latest.get("JobState")!="PENDING" or int(latest.get("Restarts",j.restarts))!=j.restarts:
                    return
                if stalled and not maintenance and not rescinded and (latest.get("Reason") or "None") != state_reason:
                    return
                if latest.get("Priority")!=0:
                    try:
                        cmd("scontrol","hold",j.key)
                    except RuntimeError:
                        current=rows(cmd("scontrol","--json","show","job",j.key)).get(j.key,{})
                        if current.get("JobState")=="PENDING" and current.get("Restarts")==j.restarts:
                            raise
                        return
                held=rows(cmd("scontrol","--json","show","job",j.key)).get(j.key,{})
                if (held.get("JobState")!="PENDING" or held.get("Priority")!=0 or
                        int(held.get("Restarts",j.restarts)) != j.restarts or
                        not node.withdraw_plan(j.native,j.restarts,grant_path,j.attempt)):
                    return
                j.state="restore" if j.remaining>0 and j.award>=0 else "pending"
                j.mask,j.since,j.loan=0,-1,False
                j.fit_windows,j.loan_windows,j.last_formal_start=[],[],-1
                j.pending_deferrals,j.preference_reason=[],""
                if stalled and not maintenance:
                    j.retry_delay = min(120, max(START_REVIEW_SECONDS, 2*j.retry_delay))
                    j.retry_at = self.p.now + j.retry_delay
                self.downgrade(j)
                self.log("withdraw",j,attempt=j.attempt,native_reason=state_reason,retry_at=j.retry_at)
                self.save()
                return
            if not saved_plan or saved_plan.get("attempt",0) != j.attempt:
                node.plan(j.native,j.restarts,j.uid,j.mask,j.budget(),j.attempt)
            self.grant(j,time.time()+8)
            if d.get("Priority")==0:
                cmd("scontrol","release",j.key)

    def end_or_requeue(self,j):
        self.ungrant(j)
        if j.reason and j.reason not in ("hard","cancel") and not j.interactive and j.budget()>0:
            cmd("scontrol","requeuehold",j.key)
        else:
            cmd("scancel",j.key)

    def reconcile(self,records,keys):
        p=self.p
        for key,d in records.items():
            native_state=d["JobState"]
            if key not in p.jobs and native_state not in TERMINAL:
                tag,tier,mode,n,mask,hard,bf,kind,hold,*timing=d["Comment"].split(",")
                uid=d["UserId"]
                entered=d.get("SubmitTime") or p.now
                j=Job(key,uid,int(tier),int(n),entered,int(mask),mode,kind=="i",bf=="1",int(hard))
                j.native=int(d["JobId"])
                j.restarts=int(d.get("Restarts",0))
                j.not_before=float(timing[0]) if timing else 0
                j.array_limit=int(d.get("ArrayTaskThrottle",0))
                j.user_hold=hold=="1"
                j.eligible=not j.user_hold
                p.submit(j)
                self.log("submit",j,uid=uid,n=j.n,mask=j.fixed,tier=j.tier,interactive=j.interactive,submitted=j.submitted,qos=qos(j))

        for key in keys:
            j=p.jobs.get(key)
            if j is None:
                continue
            d=records.get(key,{})
            state=d.get("JobState","MISSING")
            gen=int(d.get("Restarts",j.restarts))
            if j.awaiting_generation>=0:
                if state=="PENDING" and gen>j.awaiting_generation:
                    j.restarts,j.awaiting_generation=gen,-1
                    self.log("requeue_ack",j,generation=gen)
                elif state=="CANCELLED" or j.reason=="cancel":
                    self.log("cancel",j,while_requeue=True)
                    p.release(j,False)
                    return
                elif state in TERMINAL:
                    cmd("scontrol","requeuehold",key)
                    return
                else:
                    j.wait_reason="等待原生重排确认" if state!="MISSING" else "原生记录需管理员对账"
                    return
            released=node.NODE/"released"/node.stamp(j.native,j.restarts)
            active=node.NODE/"active"/node.stamp(j.native,j.restarts)
            # The prolog may have started and finished a short job between controller polls.
            receipt=None
            if released.exists():
                receipt=json.loads(released.read_text())
            if j.state=="saving" and not j.notified:
                stop=node.NODE/"stops"/node.stamp(j.native,j.restarts)
                if stop.exists():
                    saved=node.check_epoch(json.loads(stop.read_text()))
                    if saved.get("attempt")==j.attempt and saved.get("request")==j.reason:
                        self.confirm_notice(j,saved["issued_at"],saved["at"])
            if j.state=="starting" and (receipt or active.exists()):
                record=receipt or json.loads(active.read_text())
                self.account_start(j,record["start"],record)
            if state=="MISSING" or state in TERMINAL or (state=="PENDING" and j.state in OCCUPIED and gen!=j.restarts):
                if j.state in OCCUPIED and active.exists():
                    # Native completion may outlive a slurmd restart. Verify release locally.
                    # Never clean up or signal a process based on a controller observation.
                    ident=node.stamp(j.native,j.restarts)
                    worker=self.release_checks.get(ident)
                    if worker is None or worker.poll() is not None:
                        self.release_checks[ident]=subprocess.Popen([sys.executable,"-EsB",str(Path(__file__).with_name("node.py")),
                                                         "verify",str(j.native),str(j.uid),str(j.restarts)])
                    return
                if receipt and j.state in OCCUPIED:
                    self.check_receipt(j,receipt)
                    target=j.held_at_dispatch+max(0,receipt["end"]-receipt["start"])
                    p.correct_interval(j,target-j.held)
                voluntary_checkpoint = (j.state=="running" and j.notified and receipt and
                                        receipt["end"] <= j.withdrawn_until and state=="COMPLETED")
                recalled=(j.state in ("saving","ending") and j.reason not in ("hard","cancel","")
                          and (j.notified or j.notice_status=="发送结果待核"))
                again=((voluntary_checkpoint or recalled) and
                       not j.interactive and j.budget()>0 and state!="TIMEOUT")
                if j.reason in ("hard","cancel") or j.budget()<=0:
                    again=False
                if state=="CANCELLED":
                    again=False
                if state=="PENDING" and gen!=j.restarts and not again and not j.interactive and j.budget()>0 and j.reason not in ("hard","cancel"):
                    # An explicitly requested native requeue begins a new ordinary round.
                    j.remaining,j.award,j.loan=0,-1,False
                    again=True
                if j.state in OCCUPIED:
                    self.ungrant(j)
                cause = ("到达时限" if j.reason=="hard" else "已取消" if j.reason=="cancel" else
                         j.return_reason if recalled else "收到通知后保存退出" if voluntary_checkpoint else
                         "Slurm 重排" if again else "")
                self.log("release",j,mask=j.mask,remaining=j.remaining,held=j.held,again=again,
                         confirmed=gen if state=="PENDING" else j.restarts,cause=cause,status=state,usage=p.usage.get(j.uid,0),
                         age=j.age,receipt_end=receipt["end"] if receipt else None)
                p.release(j,again)
                if again:
                    if state in TERMINAL or state=="MISSING":
                        j.awaiting_generation=gen
                    else:
                        j.restarts=gen
                    self.log("requeue",j,state=j.state,age=j.age,remaining=j.remaining,held=j.held,usage=p.usage.get(j.uid,0))
                    self.save()
                    if j.awaiting_generation>=0 and state!="MISSING":
                        cmd("scontrol","requeuehold",key)
                continue
            if j.state in ("pending","restore"):
                base,elevated,_=authorized(j.uid)
                j.array_limit=int(d.get("ArrayTaskThrottle",j.array_limit))
                j.native_ready=(base>0 and j.not_before<=p.now and
                            d.get("Reason") not in ("Dependency","DependencyNeverSatisfied","BeginTime")
                            and (d.get("Dependency") in ("(null)","",None) or ("(fulfilled)" in d["Dependency"] and "(unfulfilled)" not in d["Dependency"])))
                j.eligible=j.native_ready and not j.user_hold
                if base and ((j.tier==1 and base!=1 and not elevated) or (j.tier==2 and base==3)):
                    self.downgrade(j)
            if j.state=="starting":
                if state=="PENDING":
                    self.pending_start(j,d)
                else:
                    j.start_reason = state
            if j.state in ("running","saving","ending"):
                if j.budget()<=0 and j.reason!="hard":
                    j.reason,j.deadline,j.state="hard",p.now,"ending"
                    self.log("hard_deadline",j,held=j.held)
                    self.save()

    def queue(self):
        p=self.p
        aging=p.aging()
        items=[]
        ranks={}
        running=p.running()
        counts={}
        for job in p.jobs.values():
            user=counts.setdefault(job.uid,dict(unfinished=0,held=0,starting=0,handoff=0,aging=0,
                                                current_guarantee=None,next_preference=None))
            user["unfinished"] += 1
            user["held"] += job.state in ("running","saving","ending")
            user["starting"] += job.state=="starting"
            user["handoff"] += bool(job.intent)
            user["aging"] += job.key in aging
            if job.owns_round():
                user["current_guarantee"] = job.key
            if job.prefer_next and job.reason != "cancel":
                user["next_preference"] = job.key
        for j in sorted(p.jobs.values(),key=p.order):
            w,u,c=p.score_parts(j)
            lane="恢复" if j.award>=0 and j.remaining>0 else "普通"
            pending=j.state in ("pending","restore")
            rank=None
            if (pending or j.loan and j.state=="running") and j.eligible and j.awaiting_generation<0:
                index=(j.tier,lane)
                ranks[index]=ranks.get(index,0)+1
                rank=ranks[index]
            reason=(j.return_reason if j.state in ("saving","ending") and j.return_reason
                    else j.wait_reason or j.reason)
            if j.state=="starting":
                reason="待节点接单" + ("，Slurm "+j.start_reason if j.start_reason else "")
            elif j.state=="saving" and j.notice_status:
                reason += " · "+j.notice_status
            blocked=[]
            target,eta=0,None
            prior=[]
            if pending:
                if j.awaiting_generation>=0:
                    reason="等待原生重排确认"
                elif not j.eligible:
                    reason="用户挂起" if j.user_hold else "等待依赖、开始时间或账户登记"
                else:
                    target,window,prior=p.waits.get(j.key,(j.fixed,math.inf,[]))
                    if j.fixed & p.offline or len(ids(ALL & ~p.offline)) < j.n:
                        reason="等待暂停分配的 Device 恢复"
                    elif not p.frozen and not prior and math.isfinite(window) and window>p.now:
                        eta=window
            elif j.state=="running" and j.loan:
                for source in j.loan_windows:
                    sponsor=p.jobs.get(source["job"])
                    if sponsor and sponsor.eligible and sponsor.state in ("pending","restore"):
                        prior.append(sponsor.key)
                        target |= p.waits.get(sponsor.key,(sponsor.reserved_mask or sponsor.fixed,))[0] & ~j.mask
            for other in running:
                overlap=target & other.mask
                if not overlap or other is j:
                    continue
                if other.state == "starting":
                    condition = "已预留设备，待节点接单"
                elif other.state in ("saving","ending") and other.deadline>=0:
                    condition = "须在 "+time.strftime("%T",time.localtime(other.deadline))+" 前交还设备"
                elif other.tier == 1:
                    condition = ("占用，释放时间未知" if math.isinf(other.budget()) else
                                 "占用，硬时限剩余 %.1fm" % (other.budget()/60))
                elif other.loan:
                    condition = "临时借卡，等待整组设备可以交接"
                else:
                    condition = ("的同档保障剩余 %.1fm" % (other.remaining/60) if other.remaining>0 else "已用完保障，正在续跑")
                blocked.append(dict(job=other.key,devices=ids(overlap),tier=other.tier,remaining=other.remaining,
                                    state=other.state,condition=f"{qos(other)} 作业{condition}"))
            next_queue=("交互结束" if j.interactive else "按保障余额优先恢复" if j.remaining>0 and j.award>=0 else
                        "普通队，保留累计有效队龄" if j.loan else "普通队，新一轮队龄")
            release = node.release_status(j.native,j.restarts) if j.mask else None
            if release:
                reason = "等待核验设备释放 · " + release
            history = self.history(j.key)
            confirmed = j.awaiting_generation if j.awaiting_generation >= 0 else j.restarts
            items.append(dict(requeues=confirmed, runs=history["runs"][-20:], total=len(history["runs"]),
                key=j.key,user=pwd.getpwuid(j.uid).pw_name,uid=j.uid,tier=j.tier,mode=j.mode,
                state=j.state,mask=j.mask,previous=j.previous,fixed=j.fixed,n=j.n,loan=j.loan,
                allocation_state={"pending":"等待","restore":"等待补保障","starting":"待节点接单",
                                  "saving":"保存交还","ending":"交还设备",
                                  "running":("临时回填" if j.loan_windows else "临时用卡") if j.loan else
                                            "保障外续跑" if j.tier != 1 and j.award >= 0 and j.remaining <= 0 else "正式持卡"}[j.state],
                user_counts=counts[j.uid],native=j.native,attempt=j.attempt,awaiting_generation=j.awaiting_generation,
                start_reason=j.start_reason,retry_at=j.retry_at,notice_status=j.notice_status,
                release_blocker=release,interactive=j.interactive,backfill=j.backfill,eligible=j.eligible,aging=j.key in aging,
                W=w,U=u,C=c,S=p.score(j),qos=qos(j),deferrals=len(j.deferrals),
                current_guarantee=j.owns_round(),prefer_next=j.prefer_next and j.reason != "cancel",
                preference_reason=j.preference_reason,terminal_ready=j.terminal_ready,held=j.held,hard=j.hard,remaining=j.remaining,
                borrowed=j.borrowed/3600,cuts=j.cuts,reason=reason,
                requested=j.n,rank=rank,lane=lane,target=target,earliest_if_unchanged=eta,
                blockers=blocked,prior_jobs=prior,loan_windows=j.loan_windows,notice_at=j.notice_at,
                handoff=ids(j.intent),reserved=ids(j.reserved_mask),next_queue=next_queue,active_generation=j.restarts,user_hold=j.user_hold,submitted=j.submitted,
                age_reason=("正在积累" if j.key in aging else "等待原生重排确认" if j.awaiting_generation>=0 else "已占满四个计时名额" if j.eligible and (j.state=="pending" or (j.loan and j.award<0)) else "暂停"),
                budget=None if math.isinf(j.budget()) else j.budget(),
                deadline=j.deadline,award=j.award,restarts=j.restarts,entered=j.entered))
        publish(RUN/"queue.json",json.dumps(dict(at=p.now,epoch=self.epoch,frozen=p.frozen,offline=ids(p.offline),
                sharing_blocks=getattr(self,"sharing_blocks",{}),
                access_mode=access.marker(),cluster=SITE["cluster"],node=SITE["node"],device_count=SITE["devices"],version=POLICY_VERSION,rules=public_rules(),pause_reason=self.block_reason if p.frozen else "",jobs=items),ensure_ascii=False))

    def tick(self):
        p=self.p
        self.release_checks={k:w for k,w in self.release_checks.items() if w.poll() is None}
        raw=rows(cmd("scontrol","--json","show","jobs"))
        now=time.time()
        if now>=self.healthy_until:
            health=cmd("sacctmgr","ping")
            if "is UP" not in health:
                raise RuntimeError("accounting unavailable")
            sql=subprocess.run(["/usr/bin/setpriv","--reuid=slurm","--regid=slurm","--init-groups","/usr/bin/mariadb",
                                "--protocol=SOCKET","--connect-timeout=2","-Ns",SITE["cluster"]+"_slurm_acct","-e","SELECT 1"],
                               text=True,capture_output=True,timeout=4)
            if sql.returncode or sql.stdout.strip()!="1":
                raise RuntimeError("accounting SQL storage unavailable")
            if now-node.HEARTBEAT.stat().st_mtime>4 or node.HEARTBEAT.read_text().strip()!=POLICY_VERSION:
                raise RuntimeError("compute watchdog unavailable")
            nodestate=fields(cmd("scontrol","-o","show","node").strip()).get("State","UNKNOWN")
            flags=set(nodestate.split("+"))
            self.node_ready=bool(flags & {"IDLE","MIXED","ALLOCATED"}) and not bool(flags & {"DRAIN","DRAINING","DOWN","FAIL","NO_RESPOND","NOT_RESPONDING","INVALID_REG"})
            self.block_reason="" if self.node_ready else "Slurm 节点状态 "+nodestate
            self.healthy_until=now+3
        ctl=BASE/"private"/"control.json"
        config=json.loads(ctl.read_text()) if ctl.exists() else {}
        self.sharing_blocks=node.sharing_blocks(config)
        p.offline=int(config.get("offline",0)) | sum(1 << i for i in self.sharing_blocks)
        enabled = access.scheduled()
        p.frozen=not enabled or bool(config.get("frozen",False)) or not self.node_ready
        if not enabled:
            self.block_reason = "本站处于直用模式" if access.marker()=="direct" else "设备使用模式待核验"
        times=[]
        for key in p.jobs.keys() | raw.keys():
            j,d=p.jobs.get(key),raw.get(key,{})
            state=d.get("JobState","MISSING")
            stamp=now
            if j is None:
                if state in TERMINAL: continue
                stamp=d.get("SubmitTime") or now
            elif j.state in OCCUPIED:
                name=node.stamp(j.native,j.restarts)
                release=node.NODE/"released"/name
                active=node.NODE/"active"/name
                receipt=json.loads(release.read_text()) if release.exists() else None
                if j.state=="starting" and (receipt or active.exists()):
                    started=(receipt or json.loads(active.read_text()))["start"]
                    if receipt:
                        times.append((max(p.now,min(now,started)),key,"start"))
                        stamp=receipt["end"]
                    else:
                        stamp=started
                elif receipt and (state in TERMINAL or state in ("MISSING","PENDING")):
                    stamp=receipt["end"]
                elif j.state=="starting" and state in ("RUNNING","COMPLETING"):
                    stamp=d.get("StartTime") or now
                elif state in TERMINAL:
                    stamp=d.get("EndTime") or now
            times.append((max(p.now,min(now,stamp)),key,"tick"))
        deferred=[]
        def existing_first(event):
            stamp,key,phase=event
            return stamp, key not in p.jobs, key, phase
        for stamp,key,phase in sorted(times,key=existing_first):
            p.advance(stamp)
            if phase=="start":
                j=p.jobs[key]
                receipt=json.loads((node.NODE/"released"/node.stamp(j.native,j.restarts)).read_text())
                self.account_start(j,receipt["start"],receipt)
                continue
            if key not in p.jobs and key in raw and raw[key].get("JobState","") not in TERMINAL:
                uid=raw[key]["UserId"]
                interactive = raw[key]["Comment"].split(",")[7] == "i"
                if (sum(j.uid==uid for j in p.jobs.values()) >= MAX_JOBS or
                        (interactive and any(j.uid == uid and j.interactive for j in p.jobs.values()))):
                    deferred.append((key,uid))
                    continue
            self.reconcile({key:raw[key]} if key in raw else {},[key])
        p.advance(now)
        # A native replacement can arrive before the previous terminal record is
        # settled. Defer only this user's import, retaining the native submit time.
        for key,uid in deferred:
            interactive = raw[key]["Comment"].split(",")[7] == "i"
            if (sum(j.uid==uid for j in p.jobs.values()) < MAX_JOBS and
                    not (interactive and any(j.uid == uid and j.interactive for j in p.jobs.values()))):
                self.reconcile({key:raw[key]},[key])
        self.controls()
        self.withdraw_orphan_notices()
        for j in p.running():
            native_state=raw.get(j.key,{}).get("JobState","")
            if native_state!="RUNNING":
                continue
            if j.state=="saving":
                if not j.notified:
                    with dispatch_lock():
                        requester = p.jobs.get(j.reason)
                        if j.reason == "admin" or (requester and requester.eligible and requester.reason!="cancel"
                                                   and requester.intent & j.mask and not self.downgrade(requester)
                                                   and not p.frozen and not (requester.intent & p.offline)):
                            self.notify(j)
                        elif requester and (not requester.eligible or requester.intent & p.offline):
                            requester.intent=0
                            self.withdraw_orphan_notices()
                        else:
                            self.withdraw_orphan_notices()
                elif not (node.NODE/"stops"/node.stamp(j.native,j.restarts)).exists():
                    self.notify(j)
            if j.state in ("saving","ending") and 0<=j.deadline<=p.now:
                if j.state!="ending":
                    j.state="ending"
                    self.save()
                self.end_or_requeue(j)
        # Quarantine any orphaned release and detect mismatched allocation owners.
        for item in node.active():
            if not any(j.native==item["job"] and j.restarts==item["gen"] and j.mask==item["mask"] for j in p.running()):
                p.offline|=item["mask"]
        for _ in range(32):
            decision=p.decide()
            if not decision:
                break
            op,j,mask,victims=decision
            if op=="reclaim":
                self.notice(j,victims,mask)
            elif op=="promote":
                p.allocate(j,mask)
                self.log("promote",j,mask=mask,remaining=j.remaining)
            elif op=="finish":
                cmd("scancel",j.key)
                break
            else:
                self.start(j,mask,op=="loan")
        observed=reporting.observe(p)
        if self.observation != observed or p.now-self.observed_at >= reporting.HEARTBEAT_SECONDS:
            data=dict(observed,policy_version=POLICY_VERSION)
            self.events.append((p.now,"observation","-",json.dumps(data,sort_keys=True)))
            self.observation,self.observed_at=observed,p.now
        self.save()
        self.queue()

    def run(self):
        while True:
            try:
                self.tick()
            except Exception:
                import traceback
                traceback.print_exc()
                self.healthy_until=0
                self.p.frozen=True
                self.block_reason="计账、节点健康或状态对账待恢复"
                # Unrenewed grants expire at the native controller. Only a
                # confirmed native hold and the node lock can withdraw a plan.
                self.save()
                self.queue()
            time.sleep(1)


if __name__=="__main__":
    Service().run()
