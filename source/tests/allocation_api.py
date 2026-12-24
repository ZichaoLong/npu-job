import json
import os
from pathlib import Path
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

SRC = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SRC))
import allocation as a
import cli


class AllocationAPI(unittest.TestCase):
    def test_typed_and_untyped_steps(self):
        def step(count, node):
            return {"tres":{"allocation":f"cpu=1,gres/npu={count},mem=0","per":{"node":node}}}
        self.assertEqual(a.step_devices(step(1,"gres/npu:id09:1"),[2,9]), [9])
        self.assertIsNone(a.step_devices(step(1,"gres/npu:1"),[2,9]))
        self.assertIsNone(a.step_devices(step(1,"gres/npu:id03:1"),[2,9]))
        self.assertEqual(a.step_devices(step(2,""),[2,9]), [2,9])

    def test_batch_never_opens_an_accelerator(self):
        with patch.dict(a.SITE, resource_pool="shared", devices=16), \
             patch.object(a,"membership",return_value="/user.slice/slurmstepd.scope/job_3/step_batch/user/task_0"), \
             patch.object(a,"grant",return_value=dict(job="3",generation=2,attempt=4,devices=[3])), \
             patch.object(a,"read_queue",return_value={}), patch.object(os,"open",side_effect=AssertionError):
            data = a.allocation()
        self.assertEqual(data["step"]["host_devices"], [3])
        self.assertEqual(data["allocation"]["attempt"], 4)
        self.assertIn("scheduler_snapshot",data["partial"])

    def test_primary_guarantee_and_hard_time_have_independent_meanings(self):
        data=dict(job="3",generation=2,attempt=9,devices=[0],allocation_id="x",epoch="e",node="n",cluster="c")
        row=dict(key="3", state="running", tier=1, loan=False, remaining=0, notice_status="",reason="")
        for hard,budget,kind in ((-1,None,"unlimited"),(7200,3540,"finite")):
            snap=dict(at=time.time(),rules=dict(grace=120))
            with patch.object(a,"identity",return_value=(data,"/test/step_batch/user/task_0")), \
                 patch.object(a,"limits",return_value=({},{})), \
                 patch.object(a,"state",return_value=(snap,dict(row,hard=hard,budget=budget))), \
                 patch.object(os,"open",side_effect=AssertionError):
                view=a.allocation()
            self.assertEqual(view["time"]["limit_kind"],kind)
            self.assertEqual(view["time"]["remaining_seconds"],budget)
            self.assertEqual(view["time"]["guarantee_kind"],"until_release")
            self.assertFalse(view["runtime"]["probed"])

    def test_match_generation_attempt_uid_and_epoch(self):
        grant = dict(job="6",generation=1,attempt=5,devices=[2],epoch="a",cluster="c",node="n")
        row = dict(native=6,uid=os.getuid(),active_generation=1,attempt=5,state="running",mask=4)
        snap = dict(epoch="a",cluster="c",node="n",at=time.time(),jobs=[row])
        with patch.object(a,"read_queue",return_value=snap):
            self.assertEqual(a.state(grant)[1],row)
            for k,v in dict(attempt=6,generation=0,devices=[3],epoch="b").items():
                self.assertIsNone(a.state(dict(grant,**{k:v}))[1])
            snap["at"]-=30
            self.assertIsNone(a.state(grant)[1])

    def test_prior_notice_is_not_active_after_requeue_or_withdrawal(self):
        row = dict(notice_status="accepted", reason="previous", notice_at=20, deadline=50)
        for state in ("starting", "running"):
            self.assertEqual(a.termination_info(dict(row, state=state), 30),
                             dict(active=False, grace_seconds=30, notice=None, reason=None,
                                  deadline=None, notice_at=None))

    def test_live_handoff_including_unconfirmed_signal(self):
        row = dict(notice_status="sending", reason="handoff", notice_at=-1, deadline=-1, state="saving")
        data = a.termination_info(row, 30)
        self.assertTrue(data["active"])
        self.assertEqual(data["notice"], "sending")
        self.assertIsNone(data["notice_at"])
        self.assertIsNone(data["deadline"])
        row.update(notice_status="accepted", notice_at=20, deadline=50)
        for state in ("saving","ending"):
            self.assertEqual(a.termination_info(dict(row, state=state), 30),
                             dict(active=True, grace_seconds=30, notice="accepted",
                                  reason="handoff", deadline=50, notice_at=20))

    def test_json_errors(self):
        for args in (["allocation"],["devices"],["show","bad"],["submit","--interactive"]):
            result=subprocess.run([sys.executable,"-B",SRC/"cli.py",*args,"--json"],capture_output=True)
            self.assertNotEqual(result.returncode,0)
            self.assertIn("error",json.loads(result.stdout))

    def test_login_transport_failure_has_one_response(self):
        with patch.object(sys,"argv",["npu-job","policy","--json"]), \
             patch.dict(cli.SITE,control_ssh="compute"), patch("builtins.print") as out, \
             patch.object(subprocess,"run",return_value=subprocess.CompletedProcess([],255,b"")):
            with self.assertRaises(SystemExit):
                cli.entry()
            self.assertEqual(out.call_count,1)
            self.assertEqual(json.loads(out.call_args.args[0])["error"]["code"], "gateway_unconfirmed")

    def test_submit_with_application_flags(self):
        with patch.object(sys,"argv",["npu-job","submit","--json","--","my-train","--json"]), \
             patch.dict(cli.SITE,control_ssh=None,devices=4), patch("builtins.print") as out, \
             patch.object(subprocess,"run",return_value=subprocess.CompletedProcess([],0,"123;c\n")) as sbatch:
            cli.main()
            self.assertIn("--parsable",sbatch.call_args.args[0])
            self.assertEqual(json.loads(out.call_args.args[0])["id"],"123")
