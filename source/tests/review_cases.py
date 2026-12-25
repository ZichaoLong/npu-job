"""Regressions for the December multi-user review, using the release modules."""
import contextlib
import json
import math
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import MagicMock, Mock, patch
import fixture
from policy_cases import req, launch
import node
import admin
import reporting
import service
from policy import ALL, Job, Policy


def handoff(p):
    op, j, mask, victims = p.decide()
    assert op == "reclaim"
    j.intent = mask
    for v in victims:
        p.request_return(v, j.key)
    return j


class ReviewCases(unittest.TestCase):
    def test_formal_report_omits_observations_before_cutoff(self):
        samples = [
            (49, {"groups": {"tier2/5-8/fixed": {"waiting": 1}}, "idle": {"handoff": 2}}),
            (50, {"groups": {}, "idle": {"no_demand": 16}}),
        ]
        with contextlib.closing(sqlite3.connect(":memory:")) as db:
            db.execute("CREATE TABLE event (seq INTEGER PRIMARY KEY, at, kind, job, data)")
            db.executemany("INSERT INTO event(at,kind,job,data) VALUES(?,'observation','-',?)",
                           [(at, json.dumps(sample)) for at, sample in samples])
            report = reporting.summarize(db, 51, 60)
        self.assertEqual(report["groups"], {})
        self.assertEqual(report["idle_device_hours"], {"no_demand": 16 * 9 / 3600})

    def test_report_counts_returned_allocations_and_restored_loans(self):
        events = [
            (0, "submit", {"tier": 3, "n": 1, "mask": 1}),
            (1, "start", {"loan": False}),
            (5, "notice", {"request": "2", "deadline": 125}),
            (6, "withdraw_notice", {"deadline": 125}),
            (8, "notice", {"request": "3", "deadline": 128}),
            (10, "release", {"receipt_end": 10, "again": True}),
            (11, "requeue", {"state": "restore"}),
            (20, "start", {"loan": True}),
            (22, "notice", {"request": "4", "deadline": 142}),
            (23, "withdraw_notice", {"deadline": 142}),
            (24, "transfer_notice", {"request": "5", "deadline": 142}),
            (25, "release", {"again": True}),
            (26, "requeue", {"state": "restore"}),
            (30, "start", {"loan": True}),
            (35, "promote", {}),
            (40, "notice", {"request": "6", "deadline": 160}),
            (41, "withdraw_notice", {"deadline": 160}),
            (45, "release", {"again": False}),
        ]
        with contextlib.closing(sqlite3.connect(":memory:")) as db:
            db.execute("CREATE TABLE event (seq INTEGER PRIMARY KEY, at, kind, job, data)")
            db.executemany("INSERT INTO event(at,kind,job,data) VALUES(?,?,'1',?)",
                           [(at, kind, json.dumps(data)) for at,kind,data in events])
            report = reporting.summarize(db, 0, 60)
            before_first_return = reporting.summarize(db, 0, 9)
        group = report["groups"]["tier3/1-2/fixed"]
        self.assertEqual((group["save_notices"], group["interruptions"]), (4, 2))
        self.assertEqual(group["restore_wait"], {"n": 1, "median_s": 24, "p95_s": 24, "max_s": 24})
        self.assertEqual(report["repeated_interruptions"], {"1": 2})
        self.assertNotIn("interruptions", before_first_return["groups"]["tier3/1-2/fixed"])

    def test_existing_peer_window_survives_two_new_low_usage_arrivals_and_reload(self):
        p = Policy()
        p.offline = ALL ^ 255
        launch(p, req(p, 1, 21, 2, fixed=192, hard=3600), 192)
        head = req(p, 2, 22, 8, fixed=255)
        p.usage[22] = 96
        self.assertIsNone(p.decide())
        for at, device in ((60, 0), (120, 1)):
            p = Policy.load(json.loads(json.dumps(p.dump())))
            p.advance(at)
            small = req(p, at, at, 1, fixed=1 << device)
            op, other, mask, _ = p.decide()
            self.assertEqual((op, other), ("loan", small))
            self.assertEqual(small.loan_windows[0]["job"], head.key)
            launch(p, small, mask, True)
            self.assertIsNone(p.decide())
            self.assertAlmostEqual(p.jobs[head.key].window, 3600)
        p.advance(3600)
        p.release(p.jobs["1"], False)
        self.assertEqual(p.decide()[1].key, head.key)

    def test_owner_wait_does_not_block_independent_owner_reclaim(self):
        p = Policy()
        launch(p, req(p, 1, 11, 1, tier=3, fixed=1), 1)
        victim = launch(p, req(p, 2, 12, 1, tier=3, fixed=2), 2)
        req(p, 3, 13, 1, tier=1, mode="wait", fixed=1)
        p.advance(2)
        owner = req(p, 4, 14, 1, tier=1, fixed=2)
        self.assertEqual(p.decide(), ("reclaim", owner, 2, [victim]))

    def test_primary_blocker_reports_the_holders_qos_and_hard_limit(self):
        for mode in ("wait", "preempt"):
            for hard, release in ((-1, "释放时间未知"), (600, "硬时限剩余 10.0m")):
                with self.subTest(mode=mode, hard=hard):
                    policy = Policy()
                    uid = os.getuid()
                    launch(policy, req(policy, 1, uid, 1, tier=1, mode=mode, fixed=1, hard=hard), 1)
                    waiting = req(policy, 2, uid, 1, tier=3, fixed=1)
                    self.assertIsNone(policy.decide())
                    backend = service.Service.__new__(service.Service)
                    backend.p = policy
                    backend.histories = {k: {"runs": []} for k in policy.jobs}
                    backend.epoch = "initial"
                    with patch.object(service, "publish") as publish:
                        backend.queue()
                    snapshot = json.loads(publish.call_args.args[1])
                    job = next(item for item in snapshot["jobs"] if item["key"] == waiting.key)
                    blocker, = job["blockers"]
                    self.assertEqual(blocker["condition"], f"primary-{mode} 作业占用，{release}")

    def test_personal_and_array_slots_reserved_during_grace(self):
        for array in (False, True):
            p = Policy()
            if not array:
                for n in range(7):
                    launch(p, req(p, n+10, 4, 1, tier=1), 1 << (n+2))
            victim = launch(p, req(p, 1, 3, 1, tier=3), 1)
            first = req(p, "51_0" if array else 51, 4, 1, fixed=1, array_limit=int(array))
            self.assertIs(handoff(p), first)
            req(p, "51_1" if array else 52, 4, 1, fixed=2, array_limit=int(array))
            self.assertIsNone(p.decide())
            p.release(victim, True)
            self.assertEqual(p.decide(), ("start", first, 1, []))

    def test_any_eight_and_fixed_four_both_receive_formal_allocations(self):
        p = Policy()
        p.offline = ALL ^ 4095
        launch(p, req(p, 1, 1, 6, fixed=4032, hard=3600), 4032)
        head = req(p, 2, 2, 8)
        self.assertIsNone(p.decide())
        p.advance(10)
        small = req(p, 3, 3, 4, fixed=15, hard=7200)
        self.assertEqual(p.decide(), ("start", small, 15, []))
        launch(p, small, 15)
        self.assertIsNone(p.decide())
        self.assertEqual((head.reserved_mask, head.window), (4080, 3600))

    def test_restoration_wins_at_handoff_even_when_same_user_has_one_slot(self):
        for same_user in (False, True):
            p = Policy()
            if same_user:
                for n in range(7):
                    launch(p, req(p, n+10, 4, 1, tier=1), 1 << (n+2))
            victim = launch(p, req(p, 1, 3, 1, tier=3), 1)
            ordinary = req(p, 40, 4, 1, fixed=1)
            self.assertIs(handoff(p), ordinary)
            restore = req(p, 41, 4 if same_user else 5, 1, fixed=1)
            restore.state, restore.award, restore.remaining = "restore", 0, 3600
            self.assertIsNone(p.decide())
            p.release(victim, True)
            self.assertEqual(p.decide(), ("start", restore, 1, []))

    def test_generation_wait_does_not_take_age_slot(self):
        p = Policy()
        jobs = [req(p, n, 3, 1) for n in range(6)]
        jobs[0].awaiting_generation = 0
        self.assertEqual(p.aging(), {"1","2","3","4"})

    def test_peer_cannot_cycle_a_loan_on_somebody_elses_window(self):
        p=Policy()
        borrower=launch(p,req(p,1,1,1,tier=3,fixed=1,hard=500),1,True)
        sponsor=req(p,2,2,2,tier=3,fixed=3)
        other=req(p,3,3,1,tier=3,fixed=1)
        borrower.loan_windows=[dict(job=sponsor.key,devices=[0],window=100)]
        self.assertFalse(p.can_take(other,borrower))
        self.assertEqual(p.reservation(other,ALL),(1,500))
        self.assertTrue(p.can_take(sponsor,borrower))
        self.assertEqual(p.reservation(sponsor,ALL),(3,0))

    def test_hold_resume_settles_the_previous_interval(self):
        p=Policy(100)
        j=req(p,1,1,1)
        svc=service.Service.__new__(service.Service)
        svc.p,svc.events,svc.save=p,[],Mock()
        for at,action,wanted in ((110,"hold",10),(120,"resume",10),(125,"hold",15)):
            socket=MagicMock()
            socket.getsockopt.return_value=service.struct.pack("3i",1,0,0)
            socket.recv.return_value=f"{action} 1".encode()
            svc.sock=Mock()
            svc.sock.accept.side_effect=[(socket,None),BlockingIOError()]
            with patch.object(service.time,"time",return_value=at):
                svc.controls()
            self.assertEqual(j.age,wanted)
            self.assertEqual(j.eligible,action=="resume")

    def test_revoke_withdraws_pending_grant_and_preserves_node_accepted_grant(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            for name in ("grants","active","released"): (root/name).mkdir()
            for key in ("1","2"): (root/"grants"/key).write_text("grant")
            (root/"active"/"1-0").write_text("{}")
            native={key:dict(JobId=key,QOS="primary-wait",UserId=71,JobState=status,Priority=100)
                    for key,status in (("1","RUNNING"),("2","PENDING"))}
            def command(*args):
                if "hold" in args:
                    self.assertEqual(args[-1],"2")
                    native["2"]["Priority"]=0
                return native
            with patch.object(admin,"BASE",root),patch.object(node,"NODE",root),patch.object(admin,"rows",side_effect=lambda x:x),patch.object(admin,"cmd",side_effect=command):
                admin.fence_unstarted(71,2,False)
            self.assertFalse((root/"grants"/"2").exists())
            self.assertTrue((root/"grants"/"1").exists())

    @patch.object(service.access, "scheduled", lambda: True)
    def test_each_notification_uses_own_issue_time_and_user_hard_limit(self):
        p = Policy(100)
        one = launch(p, req(p, 1, 1, 1, tier=3), 1)
        two = launch(p, req(p, 2, 2, 1, tier=3), 2)
        requester = req(p, 3, 3, 2)
        svc = service.Service.__new__(service.Service)
        svc.p, svc.events, svc.save = p, [], Mock()
        with patch.object(service.time, "time", side_effect=[100,108]), patch.object(node,"save_deadline"), patch.object(service,"cmd"), patch.object(service,"dispatch_lock"), patch.object(service,"authorized",return_value=(2,False,True)):
            svc.notice(requester,[one,two],3)
        self.assertEqual((one.deadline,two.deadline),(220,228))
        self.assertEqual(len([v for v in svc.events if v[1]=="notice"]),2)
        short=launch(p,req(p,4,4,1,tier=3,hard=20),4)
        other=req(p,5,5,1,fixed=4)
        with patch.object(service.time,"time",return_value=115), patch.object(node,"save_deadline"), patch.object(service,"cmd"), patch.object(service,"dispatch_lock"), patch.object(service,"authorized",return_value=(2,False,True)):
            svc.notice(other,[short],4)
        self.assertEqual(short.deadline,120)

    def test_cancelled_request_withdraws_only_the_recall_deadline(self):
        p=Policy(100)
        victim=launch(p,req(p,1,1,1,tier=3,hard=600),1)
        owner=req(p,2,2,1,fixed=1)
        handoff(p)
        victim.notified=True
        svc=service.Service.__new__(service.Service)
        svc.p,svc.events=p,[]
        p.release(owner,False)
        with patch.object(node,"withdraw_deadline",return_value=True):
            svc.withdraw_orphan_notices()
        self.assertEqual((victim.state,victim.deadline,victim.budget()),("running",-1,600))
        self.assertEqual(victim.withdrawn_until,220)

    @patch.object(service.access, "scheduled", lambda: True)
    def test_full_account_replacement_is_imported_without_stopping_other_users(self):
        p=Policy(100)
        for key in range(2,34):
            j=req(p,key,71,1)
            j.eligible=False
            j.user_hold=True
        new_key="34"
        def row(key, uid=71):
            return dict(JobId=str(key),JobState="PENDING",Comment="as1,2,preempt,1,0,-1,1,b,1,0",
                        UserId=uid,SubmitTime=105,Priority=0,Reason="JobHeldUser")
        raw={str(i):row(i) for i in range(2,35)}
        raw["33"]["JobState"]="CANCELLED"
        raw["40"]=row(40,72)
        raw["40"]["Comment"]=raw["40"]["Comment"].replace(",b,1,",",b,0,")
        svc=service.Service.__new__(service.Service)
        svc.p,svc.events,svc.release_checks,svc.healthy_until=p,[],{},1000
        svc.node_ready,svc.observation,svc.observed_at=True,None,0
        svc.controls,svc.save,svc.queue=Mock(),Mock(),Mock()
        svc.start=lambda j,mask,loan: p.allocate(j,mask,loan)
        with tempfile.TemporaryDirectory() as tmp, contextlib.ExitStack() as stack:
            root=Path(tmp)
            for name, value in ((service,"BASE"),(node,"NODE")):
                stack.enter_context(patch.object(name,value,root))
            stack.enter_context(patch.object(service.time,"time",return_value=110))
            stack.enter_context(patch.object(service,"rows",return_value=raw))
            stack.enter_context(patch.object(service,"cmd",return_value=""))
            stack.enter_context(patch.object(service,"authorized",return_value=(2,False,True)))
            svc.tick()
        self.assertEqual(sum(j.uid==71 for j in p.jobs.values()),32)
        self.assertIn(new_key,p.jobs)
        self.assertNotIn("33",p.jobs)
        self.assertEqual(p.jobs["40"].state,"running")
        self.assertFalse(p.frozen)

if __name__=="__main__":
    unittest.main(verbosity=2)
