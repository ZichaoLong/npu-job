#!/usr/bin/python3 -EsB
"""Exercise the installed services with real Slurm in the private HCE role test."""
import json
import os
from pathlib import Path
import pty
import re
import select
import socket
import sqlite3
import subprocess
import sys
import time

lib=Path("/usr/local/lib/npu-job-scheduler")
sys.path.insert(0,str(lib))
import service
import node
from settings import SITE

lab=Path("/run/role-test")
assert socket.gethostname()=="npu-lab01" and SITE["cluster"]=="npu_lab" and SITE["devices"] >= 4 and lab.is_dir()
test_user="npulabpeer"
queue=Path("/run/npu-job-scheduler/queue.json")


def run(*args):
    p=subprocess.run(args,cwd="/tmp",text=True,capture_output=True,timeout=25)
    if p.returncode:
        raise RuntimeError((args,p.stdout,p.stderr))
    return p.stdout.strip()


def as_user(user):
    return ["setpriv","--reuid="+user,"--regid="+user,"--init-groups"]


def submit(user,device,command,qos="standard",seconds=None):
    opts=["npu-job","submit","--qos",qos,"--device-ids",device]
    if seconds:
        opts+=["--time",str(seconds)+"s"]
    out=run(*as_user(user),*opts,"--",*command)
    return re.search(r"Submitted batch job (\d+)",out)[1]


def jobs():
    return {j["key"]:j for j in json.loads(queue.read_text())["jobs"]}


def until(condition,label,timeout=55):
    deadline=time.monotonic()+timeout
    while time.monotonic()<deadline:
        result=condition()
        if result:
            return result
        time.sleep(.15)
    raise AssertionError((label,jobs()))


def state(key,name):
    return until(lambda: (j if (j:=jobs().get(key)) and j["state"]==name else None),(key,name))


def clean():
    for key in run("squeue","-a","-h","-o","%i").split():
        run("scancel",key)
    until(lambda:not jobs() and not node.active(),"empty lab")


def controller():
    # Faults are injected only in this test process; installed code and native
    # commands run normally whenever the harness has not set a private marker.
    original_cmd,original_stop=service.cmd,node.save_deadline
    issue,dispatch=service.Service.notice,service.Service.dispatch
    def command(program,*args):
        if program=="scancel" and "--signal=USR1" in args:
            if (lab/"signal-fail").exists():
                raise RuntimeError("qualification: native signal command unavailable")
        return original_cmd(program,*args)
    def after_receipt(*args,**kw):
        original_stop(*args,**kw)
        if (lab/"crash-after-receipt").exists():
            (lab/"crash-after-receipt").unlink()
            os._exit(47)
    def before_notice(s,request,victims,mask):
        if (lab/"pause-before-notice").exists():
            (lab/"decision-ready").touch()
            until(lambda:not (lab/"pause-before-notice").exists(),"resume notice")
        return issue(s,request,victims,mask)
    def before_dispatch(s,j,mask,loan):
        if j.fit_windows and (lab/"late-prolog").exists():
            (lab/"prolog-window").write_text(json.dumps([j.key,j.last_formal_start]))
        return dispatch(s,j,mask,loan)
    service.cmd,node.save_deadline=command,after_receipt
    service.Service.notice,service.Service.dispatch=before_notice,before_dispatch
    service.Service().run()


def instrumented():
    run("systemctl","stop","npu-job-scheduler.service")
    log=(lab/"npu-job-scheduler.log").open("a")
    proc=subprocess.Popen([sys.executable,"-EsB",__file__,"controller"],stdout=log,stderr=log)
    log.close()
    (lab/"npu-job-scheduler.pid").write_text(str(proc.pid))
    until(lambda:time.time()-json.loads(queue.read_text())["at"]<3 and proc.poll() is None,"test controller")
    return proc


def personal_rounds():
    a = submit("labuser", "0", ["sleep","300"])
    assert state(a,"running")["current_guarantee"]
    pidfile = "/tmp/personal-round-pid"
    b = submit("labuser", "1", ["bash","-c","echo $$ > "+pidfile+"; exec sleep 300"], "priority")
    assert state(b,"running")["loan"]
    pid = Path(pidfile)
    until(pid.exists, "borrower process")
    process = pid.read_text().strip()
    c = submit("labuser", "2", ["python3","-c","import signal,time,sys; signal.signal(signal.SIGUSR1,lambda *_:sys.exit(0)); time.sleep(300)"])
    assert state(c,"running")["loan"]
    for choice in (c,b):
        assert ("下轮首选 "+choice) in run(*as_user("labuser"), "npu-job","prefer",choice)
    denied = subprocess.run([*as_user(test_user),"npu-job","prefer",b], cwd="/tmp",text=True,capture_output=True,timeout=12)
    assert denied.returncode and "not your job" in denied.stderr
    run("systemctl","restart","npu-job-scheduler.service")
    until(lambda:jobs()[b]["prefer_next"] and jobs()[a]["current_guarantee"],"saved preference")
    peer = submit(test_user, "2", ["sleep","90"])
    assert state(peer,"running")["current_guarantee"]
    assert jobs()[a]["current_guarantee"] and jobs()[b]["loan"] and jobs()[b]["prefer_next"]
    until(lambda:jobs().get(c,{}).get("restarts",0)>0,"borrower requeued")
    run(*as_user("labuser"),"npu-job","cancel",a)
    until(lambda:jobs()[b]["current_guarantee"] and not jobs()[b]["prefer_next"],"in-place guarantee")
    assert jobs()[b]["restarts"]==0 and jobs()[b]["mask"]==2
    assert pid.read_text().strip()==process and Path("/proc",process).exists()
    assert "当前保障" in run(*as_user("labuser"),"npu-job","queue")
    assert "本人当前保障 "+b in run(*as_user("labuser"),"npu-job","show",b)
    run(*as_user(test_user),"npu-job","cancel",peer)
    assert state(c,"running")["loan"]
    print("PERSONAL_ROUND_RESULT=0",json.dumps(dict(current=a,preferred=b,requeued=c,peer=peer,same_pid=True)),flush=True)


def acceptance():
    run("useradd","-m",test_user)
    run("npu-job","admin","enroll",test_user,"--tier","3")
    run("npu-job","admin","open",test_user)
    cfg=Path("/etc/slurm/slurm.conf")
    original=cfg.read_bytes()
    prolog="/root/lab/window-prolog"
    run("install","-m","0755",__file__,prolog)
    cfg.write_bytes(original.replace(b"Prolog="+bytes(str(lib/"node.py"),"ascii"),b"Prolog="+prolog.encode()))
    run("scontrol","reconfigure")
    proc=instrumented()
    payload=Path("/tmp/lab-checkpoint.py")
    payload.write_text('''import os, signal, time
from pathlib import Path
checkpoint=Path("/tmp/lab-checkpoint")
if checkpoint.exists():
    Path("/tmp/lab-restored").write_text(checkpoint.read_text())
    deadline=time.monotonic()+5
else:
    deadline=time.monotonic()+500
def save(signum,frame):
    time.sleep(2)
    temp=checkpoint.with_suffix(".tmp")
    temp.write_text(os.environ["SLURM_JOB_ID"])
    temp.replace(checkpoint)
    raise SystemExit(0)
signal.signal(signal.SIGUSR1,save)
Path("/tmp/lab-handler-ready").touch()
while time.monotonic()<deadline: time.sleep(.1)
''')
    try:
        a=submit("labuser","1",["sleep","500"],"primary-wait")
        state(a,"running")
        head=submit(test_user,"0,1",["sleep","5"])
        state(head,"pending")
        loan=submit(test_user,"0",["python3",str(payload)],seconds=600)
        assert state(loan,"running")["loan"]
        until(lambda:Path("/tmp/lab-handler-ready").exists(),"signal handler")
        audit=json.loads(run("npu-job","admin","audit"))
        assert audit["status"]=="ok" and audit["assigned"]==[0,1],audit
        (lab/"signal-fail").touch()
        run("scancel",a)
        failed=until(lambda:next((j for j in jobs().values() if j["key"]==loan and j["notice_status"]=="未获发送成功回执"),None),"failed notification")
        assert failed["deadline"]<0 and not (node.NODE/"stops"/node.stamp(failed["native"],failed["restarts"])).exists()
        (lab/"crash-after-receipt").touch()
        (lab/"signal-fail").unlink()
        assert proc.wait(timeout=15)==47
        run("systemctl","start","npu-job-scheduler.service")
        state(head,"running")
        until(lambda:Path("/tmp/lab-restored").exists(),"script read checkpoint")
        assert Path("/tmp/lab-restored").read_text()==loan
        until(lambda:jobs().get(loan,{}).get("state")=="running" and jobs()[loan]["restarts"]>0,
              "resumed generation accounted")
        with sqlite3.connect(service.BASE/"private/jobs.sqlite") as db:
            events=[(kind,json.loads(data)) for kind,data in db.execute("SELECT kind,data FROM event WHERE job=? ORDER BY seq",(loan,))]
        notices=[v for kind,v in events if kind=="notice"]
        assert len(notices)==1 and abs(notices[0]["deadline"]-notices[0]["issued_at"]-120)<.01,notices
        assert any(kind=="requeue" for kind,_ in events) and len([1 for kind,_ in events if kind=="start"])==2,events
        print("LOAN_CHECKPOINT_RESTART_RESULT=0",json.dumps(dict(loan=loan,head=head,grace=120)),flush=True)
        clean()

        proc=instrumented()
        a=submit("labuser","1",["sleep","400"],"primary-wait",135)
        state(a,"running")
        head=submit(test_user,"0,1",["sleep","5"])
        state(head,"pending")
        (lab/"late-prolog").touch()
        late=submit(test_user,"0",["sleep","200"],seconds=24)
        j=state(late,"running")
        assert j["loan"] and j["award"]<0 and j["loan_windows"][0]["job"]==head,j
        latest=json.loads((lab/"prolog-window").read_text())[1]
        start=json.loads((node.NODE/"active"/node.stamp(j["native"],j["restarts"])).read_text())["start"]
        assert start>latest
        print("LATE_NODE_WINDOW_RESULT=0",json.dumps(dict(latest=latest,accepted=start,loan=late)),flush=True)
        (lab/"late-prolog").unlink()
        clean()

        blocker=submit("labuser","3",["sleep","300"])
        state(blocker,"running")
        cpus=re.search(r"CPUs=(\d+)",cfg.read_text())[1]
        stalled=run(*as_user(test_user),"sbatch","--parsable","--gres=npu:id00:1","--cpus-per-task="+cpus,"--wrap=sleep 8")
        j=state(stalled,"starting")
        assert j["C"]==0 and j["held"]==0
        retried=until(lambda:next((v for v in jobs().values() if v["key"]==stalled and v["retry_at"]>time.time()),None),"native pending rollback",65)
        replacement=submit("labuser","0",["sleep","6"],"primary-preempt")
        state(replacement,"running")
        assert retried["held"]==0 and retried["W"]*3600>=29
        print("NATIVE_PENDING_RELEASE_RESULT=0",json.dumps(dict(job=stalled,reason=retried["start_reason"],replacement=replacement)),flush=True)
        clean()

        run("npu-job","admin","grant",test_user)
        lower=submit("labuser","2",["sleep","200"])
        state(lower,"running")
        wait=submit("labuser","2",["sleep","6"],"primary-wait")
        state(wait,"pending")
        urgent=submit(test_user,"2",["sleep","6"],"primary-preempt")
        state(urgent,"running")
        assert jobs()[wait]["state"]=="pending"
        print("PRIMARY_HANDOFF_RESULT=0",json.dumps(dict(wait=wait,preempt=urgent,lower=lower)),flush=True)
        clean()

        v=submit("labuser","2",["sleep","180"])
        state(v,"running")
        (lab/"pause-before-notice").touch()
        r=submit(test_user,"2",["sleep","10"],"primary-preempt")
        until(lambda:(lab/"decision-ready").exists(),"decision computed")
        run("npu-job","admin","revoke",test_user)
        (lab/"pause-before-notice").unlink()
        until(lambda:jobs().get(r,{}).get("qos")=="standard","downgrade")
        assert jobs()[v]["state"]=="running" and jobs()[v]["deadline"]<0
        print("REVOKE_BEFORE_SIGNAL_RESULT=0",r,v,flush=True)
        clean()

        master,slave=pty.openpty()
        try:
            terminal=subprocess.Popen([*as_user(test_user),"npu-job","submit","--interactive","--device-ids","0"],
                                      stdin=slave,stdout=slave,stderr=slave,cwd="/tmp",env=dict(os.environ,HOME="/tmp",TERM="xterm"))
            os.close(slave)
            j=until(lambda:next((v for v in jobs().values() if v["interactive"] and v["terminal_ready"]>=0),None),"usable Bash prompt")
            os.write(master,b'printf "interactive-%s\\n" verified\nexit\n')
            terminal.wait(timeout=20)
            output=b""
            while select.select([master],[],[],.2)[0]:
                try: output+=os.read(master,4096)
                except OSError: break
            assert b"interactive-verified" in output and terminal.returncode==0
            print("INTERACTIVE_PROMPT_RESULT=0",j["key"],flush=True)
        finally:
            os.close(master)
        clean()
        proc.terminate()
        proc.wait(timeout=10)
        run("systemctl","start","npu-job-scheduler.service")
        until(lambda:time.time()-json.loads(queue.read_text())["at"]<2,"steady scheduler")
        personal_rounds()
        clean()
    finally:
        if proc.poll() is None:
            proc.terminate()
            proc.wait(timeout=10)
        for flag in ("pause-before-notice","signal-fail","crash-after-receipt","late-prolog"):
            (lab/flag).unlink(missing_ok=True)
        run("systemctl","restart","npu-job-scheduler.service")
        cfg.write_bytes(original)
        run("scontrol","reconfigure")
        clean()
        run("npu-job","admin","close",test_user)


if os.environ.get("SLURM_SCRIPT_CONTEXT")=="prolog_slurmd":
    wait=lab/"prolog-window"
    if wait.exists() and (lab/"late-prolog").exists():
        key,limit=json.loads(wait.read_text())
        if key==os.environ.get("SLURM_JOB_ID"):
            time.sleep(max(0,limit+2-time.time()))
    os.execv(str(lib/"node.py"),[str(lib/"node.py")])
elif sys.argv[1:]==["controller"]:
    controller()
else:
    acceptance()
