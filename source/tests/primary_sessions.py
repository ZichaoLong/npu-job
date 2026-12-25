"""Cross-layer contract for interactive time, grants and attached terminals."""
import contextlib
import io
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch, Mock

import fixture
import cli
import node
import service
from policy import ALL, Job, Policy, QOS, public_rules


class Sessions(unittest.TestCase):
    def test_interactive_time_and_per_account_limit(self):
        caps = public_rules()["interactive_seconds_by_qos"]
        for q, (tier, mode) in QOS.items():
            limit = None if q.startswith("primary-") else 3600
            self.assertEqual(caps[q], limit)
            for requested in (-1, 1200, 3600, 3601, 7200):
                p = Policy(100)
                j = Job("10", 51, tier, 1, p.now, mode=mode, interactive=True, hard=requested)
                p.submit(j)
                with self.assertRaises(ValueError):
                    p.submit(Job("11", 51, 1, 1, p.now, interactive=True))
                expected = requested if limit is None or 0 < requested <= limit else limit
                self.assertEqual(j.hard, expected)
                p.allocate(j, 1)
                p.advance(100+min(3700,expected if expected>0 else 3700))
                p = Policy.load(json.loads(json.dumps(p.dump())))
                j = p.jobs["10"]
                self.assertEqual(j.budget(), math.inf if expected == -1 else max(0,expected-3700))
                if requested == -1 and tier == 1:
                    other = Job("12", 52, 1, 1, p.now, fixed=1)
                    p.submit(other)
                    self.assertTrue(math.isinf(p.device_times(other,ALL)[0]))
                    self.assertIsNone(p.decide())
                    self.assertEqual(j.state,"running")
                p.release(j,True)
                self.assertNotIn("10",p.jobs)

    def test_only_eligible_interactive_cli_accepts_long_times(self):
        for q in QOS:
            for duration, hard in (([], -1), (["--time","2h"],7200), (["--time","60m"],3600)):
                with patch.object(sys, "argv", ["npu-job","submit","--interactive","--qos",q,*duration]), \
                     patch.dict(os.environ, {}, clear=True), patch.dict(cli.SITE, control_ssh=None), \
                     patch.object(cli.interactive_session,"launch",return_value=0) as run, \
                     contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as exc:
                    cli.main()
                if q in ("standard","priority") and hard > 3600:
                    run.assert_not_called()
                    self.assertEqual(exc.exception.code,2)
                else:
                    self.assertIn(f"--comment=as1:-:1,{hard},i",run.call_args.args[1])
                    self.assertEqual(exc.exception.code,0)

    @patch.object(service.access, "scheduled", lambda: True)
    def test_dispatch_budget_and_pending_downgrade(self):
        for tier, hard, expected in ((1,-1,-1),(1,7200,7200),(2,-1,3600),(3,7200,3600),(3,1200,1200)):
            j=Job("5",51,1,1,5,mode="wait",interactive=True,hard=hard)
            s=service.Service.__new__(service.Service)
            s.p,s.events,s.save,s.grant=Policy(10),[],Mock(),Mock()
            s.p.submit(j)
            with patch.object(service,"authorized",return_value=(tier,False,True)), \
                 patch.object(service,"cmd") as cmd, patch.object(service,"dispatch_lock"), \
                 patch.object(service,"rows",return_value={"5":{"JobId":5}}), \
                 patch.object(node,"plan") as plan:
                s.start(j,1,False)
                if tier != 1:
                    plan.assert_not_called()
                    self.assertEqual((j.tier,j.hard,j.state),(tier,expected,"pending"))
                    s.start(j,1,False)
                limit="UNLIMITED" if expected<0 else str(expected//60+1)
                self.assertIn("TimeLimit="+limit,cmd.call_args_list[0].args)
                self.assertEqual(plan.call_args.args[4],math.inf if expected<0 else expected)
                self.assertEqual(j.hard,expected)

    def test_connect_repeat_host_and_image_with_distinct_steps(self):
        for flags, image in (([],False),([],True),(["--host"],True)):
            job=dict(JobId=87,JobState="RUNNING",UserId=os.getuid(),NodeList="node")
            for _ in range(2):
                with patch.object(sys,"argv",["npu-job","connect","87",*flags,"--","pwd"]), \
                     patch.object(cli,"rows",return_value={"87":job}), patch.dict(cli.SITE, control_ssh=None), \
                     patch.object(subprocess,"run",return_value=subprocess.CompletedProcess([],0,"")), \
                     patch.object(subprocess,"check_output",return_value="node\n"), \
                     patch.object(cli.containers,"lookup",return_value=image), \
                     patch.object(os,"execv",side_effect=SystemExit) as execute, self.assertRaises(SystemExit):
                    cli.main()
                argv=execute.call_args.args[1]
                self.assertIn("--overlap",argv)
                self.assertIn("--jobid=87",argv)
                self.assertEqual("exec" in argv, bool(image and not flags))
                self.assertEqual(argv[-1],"pwd")

    def test_connect_rejects_pending_or_foreign_job(self):
        for state,uid in (("RUNNING",os.getuid()+1),("PENDING",os.getuid()),("COMPLETED",os.getuid())):
            with patch.object(sys,"argv",["npu-job","connect","87"]), \
                 patch.object(cli,"rows",return_value={"87":dict(JobState=state,UserId=uid)}), \
                 patch.dict(cli.SITE,control_ssh=None), contextlib.redirect_stderr(io.StringIO()), \
                 patch.object(subprocess,"run",return_value=subprocess.CompletedProcess([],0,"")), \
                 patch.object(os,"execv") as execute, self.assertRaises(SystemExit):
                cli.main()
            execute.assert_not_called()

    def test_rendered_slurm_lua(self):
        lua=shutil.which("lua") or shutil.which("texlua")
        if not lua:
            self.skipTest("Lua interpreter unavailable")
        root=Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as work:
            path=Path(work)
            (path/"access").write_text("scheduled\n")
            (path/"user-51").write_text("1 0 1\n")
            (path/"user-52").write_text("3 0 1\n")
            script=(root/"job_submit.lua.in").read_text().replace("@CAPACITY@","16").replace("@CLUSTER@","test")
            script=script.replace("@INTERACTIVE_SECONDS@","3600").replace("/var/lib/npu-job-scheduler/admission",work)
            (path/"submit.lua").write_text(script + r'''
slurm={SUCCESS=0,ERROR=1,jobs={},log_user=function() end}
local function run(qos,uid,hard,native,batch,expected)
  local d={qos=qos,user_id=uid,tres_per_node="gres/npu:id15:1",
           comment="as1:-:1,"..hard..",b", time_limit=native,script=batch and "exec true" or nil}
  local rc=slurm_job_submit(d,{},uid)
  if not expected then assert(rc==1) return end
  assert(rc==0)
  local fields={}
  for v in string.gmatch(d.comment,"[^,]+") do table.insert(fields,v) end
  assert(tonumber(fields[5])==32768 and tonumber(fields[6])==expected,d.comment)
  assert(fields[8]==(batch and "b" or "i") and d.requeue==(batch and 1 or 0))
end
for _,q in pairs({"primary-wait","primary-preempt","standard","priority"}) do
  local primary=q:find("primary")==1
  run(q,51,-1,4294967294,false,primary and -1 or 3600)
  run(q,51,-1,4294967295,false,primary and -1 or 3600)
  run(q,51,7200,nil,false,primary and 7200 or 3600)
  run(q,51,7200,10,false,600)
  run(q,51,-1,nil,true,-1)
end
run("primary-wait",52,-1,nil,false,nil)
slurm.jobs[80]={user_id=51,partition="test-interactive",job_state=1}
run("primary-wait",51,-1,nil,false,nil)
run("priority",51,-1,nil,true,-1)
''')
            subprocess.run([lua,path/"submit.lua"],check=True,capture_output=True,timeout=10)
