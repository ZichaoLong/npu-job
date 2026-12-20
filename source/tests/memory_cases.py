"""Small, unprivileged policy tests. No host files are changed."""
import sys
import tempfile
import json
import unittest
from pathlib import Path

sys.path.insert(0,str(Path(__file__).resolve().parents[2]/"host/shared-pool"))
import memory_policy as policy


def entry(uid, job, base, anon, shm=0, cache=0):
    return dict(uid=uid,job=job,base=base,anon=anon,charged=anon+shm,current=anon+shm+cache)


class Policy(unittest.TestCase):
    def test_idle_entitlement_does_not_transfer(self):
        day = entry(1,0,8,200)
        accounts, candidate = policy.rank([day,entry(1,1,256,100),entry(1,2,128,180)])
        self.assertEqual(accounts[0]["extra"],244)
        self.assertIs(candidate,day)

    def test_aggregate_and_select_largest_overage(self):
        j = entry(2,2,64,170)
        accounts, candidate = policy.rank([entry(1,0,8,160),j,entry(2,0,8,99),entry(3,3,512,500)])
        self.assertEqual([x["uid"] for x in accounts],[2,1,3])
        self.assertEqual(candidate,j)

    def test_cache_and_orphan_shmem(self):
        for row in (entry(1,0,8,8,0,2048),entry(2,0,8,2,16),entry(3,1,64,64)):
            self.assertIsNone(policy.rank([row])[1])

    def test_inactive_and_invalid_config(self):
        self.assertEqual(policy.settings({"hard_gib":1})["mode"],"off")
        for value in (0,-1,80,False):
            with self.assertRaises(ValueError):
                policy.settings({"hard_gib":128, "memory_policy":{"mode":"observe","critical_margin_gib":value}})

    def test_throttle_ownership(self):
        with tempfile.TemporaryDirectory() as t:
            pool=Path(t)
            d=pool/'user-20.slice'
            d.mkdir()
            high=d/'memory.high'
            high.write_text("23")
            for inode, cap, result in [(0,"23","23"),(d.stat().st_ino,"1","23"),(d.stat().st_ino,"23","max")]:
                policy.save(pool/"throttle.json",dict(inode=inode,path=str(d),limit=cap))
                policy.restore(pool,pool)
                self.assertEqual(high.read_text(),result)
            self.assertFalse(policy.lease_path(pool,str(pool/'slurmstepd.scope/system')))

    def test_job_reuse(self):
        a=dict(job=1,uid=21,gen=0,mask=3,sluid="aaa",attempt=1,boot='one')
        for k in a:
            self.assertNotEqual(policy.generation(a),policy.generation(dict(a,**{k:None})))

    def test_status_is_passive_with_or_without_fresh_snapshot(self):
        import contextlib
        import io
        import runpy
        import time
        from unittest.mock import patch
        script = str(Path(policy.__file__).parent / "npu-job-devpool")
        cfg = dict(hard_gib=128, warning_gib=88, reserved_cpus=[1], memory_policy=dict(mode="observe"))
        snapshot = dict(at=time.time(), pressure="normal", hard=128*policy.GIB, mode="observe")
        files = {"pool.json": json.dumps(cfg), "memory.events": "max 0\noom_kill 0",
                 "meminfo":"MemAvailable: 9999 kB", "memory.current":"10", "memory.max":str(128*policy.GIB),
                 "cpuset.cpus.effective":"0,2-3", "cpuset.mems.effective":"0","panic_on_oom":"0"}
        def read(p):
            if p.name not in files:
                raise FileNotFoundError
            return files[p.name]
        for data, pressure in ((None,"unknown"),(snapshot,"normal"),(dict(snapshot,at=0),"unknown")):
            if data:
                files["memory.json"]=json.dumps(data)
            stream=io.StringIO()
            with patch.object(sys,"argv",[script,"status"]), patch.object(sys,"path",sys.path.copy()), \
                    patch.object(Path,"read_text",read), patch.object(policy,"Guard",side_effect=AssertionError), \
                    contextlib.redirect_stdout(stream):
                runpy.run_path(script,run_name="__main__")
            row=json.loads(stream.getvalue())
            self.assertEqual((row["pressure"],row["mode"],row["cpu_count"]),(pressure,"observe",3))

    def test_process_identity_is_rechecked_before_signal(self):
        from unittest.mock import patch
        row=dict(path="/sys/fs/cgroup/user.slice/user-123.slice",uid=123)
        for start,path in (("9","old"),("1","moved")):
            with patch.object(policy.os,"pidfd_open",return_value=10,create=True), \
                    patch.object(policy.os,"close"), patch.object(policy,"identity",return_value=(start,path,0,0)), \
                    patch.object(policy.signal,"pidfd_send_signal",create=True) as send:
                self.assertEqual(policy.stop_users(row,[],[(123,("1","old"))]),0)
                send.assert_not_called()

    def fixture(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        pool, active, state = base/"pool", base/"active", base/"state"
        job = pool/"slurmstepd.scope/job_12"
        for d in (job, active, state):
            d.mkdir(parents=True)
        for d in (pool,job):
            (d/"memory.current").write_text("123")
            (d/"memory.stat").write_text("anon 123\nfile 0\nshmem 0")
            (d/"memory.high").write_text("max")
        (pool/"memory.max").write_text("128")
        (pool/"memory.events.local").write_text("max 0")
        rec = dict(job=12,uid=21,gen=0,mask=1,sluid="aaa",attempt=1,boot=policy.BOOT.read_text().strip())
        policy.save(active/"12-0", rec)
        guard = policy.Guard(pool,state,dict(hard_gib=128,memory_policy=dict(mode="enforce")),
                             lambda:{21:[]},active=active,config=None,unit=1)
        return guard,job

    def test_reconcile_both_directions_and_recover(self):
        from unittest.mock import patch
        guard, job = self.fixture()
        alias = job.with_name("job_13")
        job.rename(alias)
        with patch.object(policy.time, "monotonic", return_value=100) as now:
            r = guard.poll()
            self.assertEqual((r["pending"],r["unknown"]),(["job_13","lease_12"],[]))
            self.assertEqual(r["reason"],"unmatched-allocation")
            now.return_value = 103
            r = guard.poll()
            self.assertEqual((r["pending"],r["unknown"]),([],["job_13","lease_12"]))
            alias.rename(job)
            self.assertFalse(guard.poll()["unknown"])
            job.rename(alias)
            self.assertTrue(guard.poll()["pending"])

    def test_pressure_races_release_high_and_retry(self):
        from unittest.mock import patch
        for exc,reason in ((ValueError(),"allocation-rejected"),(ConnectionRefusedError(),"scheduler-unavailable")):
            guard,job = self.fixture()
            with patch.object(policy.time,"monotonic",return_value=100) as now, \
                    patch.object(policy,"stop_job",side_effect=exc) as stop:
                guard.lastgrow = 100
                guard.poll()
                self.assertTrue((guard.state/"throttle.json").exists())
                now.return_value = 101
                self.assertEqual(guard.poll()["reason"],reason)
                self.assertEqual((job/"memory.high").read_text(),"max")
                self.assertFalse((guard.state/"throttle.json").exists())
                self.assertIsNone(guard.throttled)
                guard.poll()
                stop.assert_called_once()

    def test_lease_disappears_before_intervention(self):
        from unittest.mock import patch
        guard,job = self.fixture()
        with patch.object(policy.time,"monotonic",return_value=100) as now, \
                patch.object(policy,"stop_job") as stop:
            guard.lastgrow = 100
            guard.poll()
            now.return_value = 101
            with patch.object(guard,"valid",side_effect=FileNotFoundError):
                self.assertEqual(guard.poll()["reason"],"target-disappeared")
            self.assertEqual((job/"memory.high").read_text(),"max")
            stop.assert_not_called()

    def test_no_candidate_is_reported_without_event_flood(self):
        guard,job = self.fixture()
        (job/"memory.stat").write_text("anon 0\nfile 123\nshmem 123")
        for _ in range(5):
            self.assertEqual(guard.poll()["reason"],"no-eligible-anonymous-memory")
        self.assertEqual(len(json.loads((guard.state/"events.json").read_text())),1)
