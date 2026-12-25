"""Window ordering, actual node acceptance, recall receipts and two-sided accounting."""
from contextlib import ExitStack
import json
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

import fixture
from policy_cases import req, launch
from policy import ALL, Policy
import admin
import node
import reporting
import service


class WindowCases(unittest.TestCase):
    def window(self, budget=-1, hard=400, backfill=True):
        p=Policy(100)
        p.offline=ALL^3
        blocker=launch(p,req(p,1,1,1,tier=1,fixed=2,hard=budget),2)
        head=req(p,2,2,2,fixed=3)
        tail=req(p,3,3,1,fixed=1,hard=hard,backfill=backfill)
        return p,blocker,head,tail

    def test_unknown_window_and_opt_out(self):
        for hard in (400,-1):
            p,blocker,head,tail=self.window(hard=hard)
            kind,job,mask,_=p.decide()
            self.assertEqual((kind,job),("loan",tail))
            p.allocate(job,mask,True)
            p.release(blocker,False)
            self.assertEqual(p.decide(),("reclaim",head,3,[tail]))
        self.assertIsNone(self.window(backfill=False)[0].decide())

    def test_original_window_and_release_margin(self):
        for actual,loan in ((110,False),(111,True)):
            p,blocker,head,tail=self.window(budget=500)
            self.assertEqual(p.decide()[:3],("start",tail,1))
            self.assertEqual((head.window,tail.last_formal_start),(600,110))
            tail.state,tail.mask,tail.since="starting",1,100
            tail.pending_deferrals=[{"job":head.key,"uid":head.uid}]
            p.advance(actual+4)
            self.assertLessEqual(p.reservation(head,3)[1],600)
            p.allocate(tail,1,actual_start=actual)
            self.assertEqual((tail.loan,bool(head.deferrals)),(loan,not loan))
            self.assertEqual(tail.age,(actual+4 if loan else actual)-100)

    def test_single_card_and_protected_handoff(self):
        p=Policy(100)
        p.offline=ALL^1
        holder=launch(p,req(p,1,11,1,tier=3,hard=7200),1)
        p.usage[22]=32
        earlier=req(p,2,22,1,tier=3)
        self.assertIsNone(p.decide())
        self.assertEqual(earlier.reserved_mask,0)
        p.advance(3700)
        fresh=req(p,3,33,1,tier=3)
        p.release(holder,False)
        self.assertIs(p.decide()[1],fresh)
        p.allocate(fresh,1)
        wait=req(p,4,44,1,tier=1,mode="wait")
        preempt=req(p,5,55,1,tier=1)
        self.assertEqual(p.decide(),("reclaim",preempt,1,[fresh]))
        preempt.intent=1
        p.request_return(fresh,preempt.key)
        p.release(fresh,True)
        self.assertIs(p.decide()[1],preempt)
        p.allocate(preempt,1)
        self.assertIsNone(p.decide())
        self.assertEqual(wait.state,"pending")

    def test_actual_age_reassigns_slots_with_two_delayed_receipts(self):
        p=Policy(100)
        for i in range(1,7):
            req(p,i,7,1)
        for key in ("1","2"):
            j=p.jobs[key]
            j.state,j.mask,j.since="starting",1<<(int(key)-1),100
        p.advance(300)
        p=Policy.load(json.loads(json.dumps(p.dump())))
        self.assertEqual(p.score_parts(p.jobs["1"])[1:],(0,0))
        p.allocate(p.jobs["2"],2,actual_start=200)
        p.allocate(p.jobs["1"],1,actual_start=150)
        self.assertEqual([p.jobs[str(i)].age for i in range(1,7)],[50,100,200,200,150,100])

    def test_primary_wait_committed_whole_set_survives_later_preempt(self):
        p=Policy(10)
        p.offline=ALL^3
        low=launch(p,req(p,1,1,2,tier=3,fixed=3,hard=200),3)
        head=req(p,2,2,2,tier=1,mode="wait",fixed=3)
        self.assertIsNone(p.decide())
        self.assertEqual((head.reserved_mask,head.window),(3,210))
        req(p,3,3,1,tier=1,fixed=1)
        self.assertIsNone(p.decide())
        self.assertEqual(low.state,"running")


class ReceiptCases(unittest.TestCase):
    def setUp(self):
        self.stack=ExitStack()
        self.addCleanup(self.stack.close)
        self.root=Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        for sub in ("active","released","plans","grants","stops","private"):
            (self.root/sub).mkdir()
        for mod,attr in ((node,"NODE"),(node,"BASE"),(service,"BASE"),(admin,"RUN")):
            self.stack.enter_context(patch.object(mod,attr,self.root))
        self.stack.enter_context(patch.object(service.access,"scheduled",return_value=True))
        self.stack.enter_context(patch.object(service,"dispatch_lock"))
        self.auth=self.stack.enter_context(patch.object(service,"authorized",return_value=(2,False,True)))
        self.s=service.Service.__new__(service.Service)
        self.s.p=Policy(100)
        self.s.save,self.s.events=Mock(),[]
        self.p=self.s.p

    def starting(self):
        j=req(self.p,1,71,1,tier=2)
        j.state,j.mask,j.native,j.since,j.attempt="starting",1,1,100,2
        d=dict(JobId=1,JobState="PENDING",Restarts=0,Reason="Resources",Priority=7)
        def native(*args):
            if "hold" in args:
                d["Priority"]=0
            return {"1":d}
        self.stack.enter_context(patch.object(service,"cmd",side_effect=native))
        self.stack.enter_context(patch.object(service,"rows",side_effect=lambda x:x))
        return j,d

    def test_retry_replaces_previous_tombstone_and_releases_capacity(self):
        j,d=self.starting()
        node.plan(1,0,71,1,-1,1)
        node.withdraw_plan(1,0,self.root/"grants/1",1)
        self.s.pending_start(j,d)
        self.assertEqual(json.loads((self.root/"plans/1-0").read_text())["attempt"],2)
        self.p.advance(131)
        self.s.pending_start(j,d)
        self.assertEqual((j.state,j.age,j.held,j.mask,j.retry_at),("pending",31,0,0,161))
        self.assertFalse((self.root/"grants/1").exists())
        self.assertTrue(json.loads((self.root/"plans/1-0").read_text())["withdrawn"])
        later=req(self.p,2,72,1,fixed=1)
        self.assertIs(self.p.decide()[1],later)

    def test_revoke_unlimited_pending_before_and_after_prolog(self):
        j,d=self.starting()
        j.interactive,j.tier,j.mode,j.hard=True,1,"wait",-1
        node.plan(1,0,71,1,float("inf"),2)
        self.s.pending_start(j,d)
        self.assertEqual((j.state,j.tier,j.hard),("pending",2,3600))
        self.assertTrue(json.loads((self.root/"plans/1-0").read_text())["withdrawn"])
        j.state,j.mask,j.tier,j.hard="starting",1,1,-1
        record=dict(uid=71,job=1,gen=0,mask=1,attempt=2,start=100)
        node.write(self.root/"active/1-0",record)
        self.s.pending_start(j,d)
        self.assertEqual(j.state,"starting")
        self.s.account_start(j,100,record)
        self.assertEqual((j.state,j.tier,j.hard),("running",1,-1))

    def test_node_receipt_wins_pending_withdrawal(self):
        j,d=self.starting()
        self.s.pending_start(j,d)
        r=dict(uid=71,job=1,gen=0,mask=1,attempt=2,start=120)
        node.write(self.root/"active/1-0",r)
        self.p.advance(133)
        self.s.pending_start(j,d)
        self.assertEqual(j.state,"starting")
        with self.assertRaises(RuntimeError):
            self.s.account_start(j,120,dict(r,attempt=1))
        self.s.account_start(j,120,r)
        self.assertEqual((j.state,j.age,j.held),("running",20,13))

    def pair(self):
        victim=launch(self.p,req(self.p,1,71,1,tier=3),1)
        victim.native,victim.attempt=1,1
        return victim,req(self.p,2,72,1,tier=2,fixed=1)

    def test_revoke_before_notice_and_incomplete_set(self):
        v,r=self.pair()
        self.auth.return_value=(3,False,True)
        with patch.object(service,"cmd") as command:
            self.s.notice(r,[v],1)
            self.assertEqual((r.tier,v.state),(3,"running"))
            self.auth.return_value=(2,False,True)
            r.tier,r.n,r.fixed=2,2,3
            launch(self.p,req(self.p,3,73,1,tier=1),2)
            self.s.notice(r,[v],3)
            command.assert_not_called()

    def test_failed_signal_retries_and_duplicate_receipt(self):
        v,r=self.pair()
        with patch.object(service,"cmd",side_effect=RuntimeError("controller unavailable")):
            self.s.notice(r,[v],1)
        self.assertEqual((v.deadline,v.notified),(-1,False))
        self.assertFalse((self.root/"stops/1-0").exists())
        self.p.advance(190)
        with patch.object(service,"cmd"), patch.object(service.time,"time",return_value=190):
            self.s.notify(v)
        self.assertEqual((v.notice_at,v.deadline),(190,310))
        v.notified,v.deadline=False,-1
        with patch.object(service,"cmd") as command:
            self.s.notify(v)
            self.s.notify(v)
            command.assert_not_called()
        self.assertEqual((v.notice_at,v.deadline),(190,310))
        self.p.release(r,False)
        self.s.withdraw_orphan_notices()
        self.assertFalse((self.root/"stops/1-0").exists())
        self.assertEqual((v.state,v.withdrawn_until),("running",310))

    def test_unknown_signal_result_requires_live_generation(self):
        v,r=self.pair()
        with patch.object(service,"cmd",side_effect=subprocess.TimeoutExpired("signal",12)):
            self.s.notice(r,[v],1)
        self.p.advance(120)
        with patch.object(service,"cmd") as command,patch.object(service,"rows",return_value={}):
            self.s.notify(v)
            self.assertEqual(command.call_count,1)
            self.assertEqual(command.call_args.args[0],"scontrol")
        self.assertEqual(v.deadline,-1)
        self.assertFalse((self.root/"stops/1-0").exists())

    def test_definite_failure_and_natural_completion_finishes_once(self):
        v,r=self.pair()
        with patch.object(service,"cmd",side_effect=RuntimeError("controller unavailable")):
            self.s.notice(r,[v],1)
        node.write(self.root/"released/1-0",dict(job=1,uid=71,attempt=1,mask=1,gen=0,start=100,end=110))
        self.p.advance(110)
        with patch.object(service,"cmd") as command:
            self.s.reconcile({"1":dict(JobState="COMPLETED",Restarts=0)},["1"])
            command.assert_not_called()
        self.assertNotIn("1",self.p.jobs)

    def test_two_snapshot_audit_distinguishes_stale_and_transient(self):
        first=dict(snapshot_at=100,differences=[["1","missing"],["2","missing"]],transitions=[])
        for at,expected in ((101,"differences"),(100,"stale")):
            second=dict(snapshot_at=at,differences=[["2","missing"]],transitions=[])
            (self.root/"queue.json").write_text(json.dumps(dict(at=at)))
            with patch.object(admin,"audit_sample",side_effect=[first,second]), patch.object(admin.time,"time",return_value=102), \
                    patch.object(admin.time,"sleep"),patch.object(admin.time,"monotonic",side_effect=[0,5]):
                result=admin.audit()
            self.assertEqual(result["status"],expected)
            self.assertIn(["1","missing"],result["transient"])
            self.assertEqual(result["differences"],[["2","missing"]] if at==101 else [])

    def test_pending_orphan_and_lease_identity(self):
        job=dict(key="7_1",state="starting",native=8,restarts=0,attempt=2,uid=71,mask=1)
        (self.root/"queue.json").write_text(json.dumps(dict(jobs=[job],at=100,frozen=False,offline=[])))
        records={k:dict(JobId=i,UserId=71,JobState="PENDING",Restarts=0,Gres="gres/npu:id00:1")
                 for k,i in (("7_1",8),("7_2",9))}
        node.plan(8,0,71,1,-1,2)
        node.write(self.root/"active/8-0",dict(job=8,gen=0,uid=71,mask=2,attempt=1))
        node.write(self.root/"active/3-0",dict(job=3,gen=0,uid=72,mask=4,attempt=1))
        with patch.object(admin,"cmd"),patch.object(admin,"rows",return_value=records):
            result=admin.audit_sample()
        self.assertEqual((result["assigned"],result["starting"]),([],[0]))
        self.assertEqual({d[0] for d in result["differences"]},{"7_1","7_2","3"})

    def test_report_clips_late_receipt_and_distinguishes_starting(self):
        j,_=self.starting()
        j.loan=True
        obs=reporting.observe(self.p)
        self.assertEqual(obs["idle"]["awaiting_node"],1)
        counts=obs["groups"]["priority/1-2/any"]
        self.assertEqual((counts["loan_devices"],counts["starting_devices"]),(0,1))
        db=sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.execute("CREATE TABLE event(seq INTEGER PRIMARY KEY, at,kind,job,data)")
        records=[(0,"submit",dict(tier=3,n=2,mask=3)),(5,"dispatch",dict(loan=True)),
                 (105,"start",dict(loan=True,actual_start=100)),(230,"release",dict(receipt_end=190))]
        for at,kind,data in records:
            db.execute("INSERT INTO event(at,kind,job,data) VALUES(?,?,'1',?)",(at,kind,json.dumps(data)))
        actual=reporting.summarize(db,150,210)["groups"]["tier3/1-2/fixed"]["loan_devices_hours"]
        self.assertAlmostEqual(actual,80/3600)


if __name__=="__main__":
    unittest.main(verbosity=2)
