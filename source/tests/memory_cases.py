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
