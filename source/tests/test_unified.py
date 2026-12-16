import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import unified


class UnifiedTests(unittest.TestCase):
    shared = {"resource_pool": "shared"}
    host = {"resource_pool": "host"}

    def test_scope_and_task_identity(self):
        for site in self.shared, self.host:
            root = unified.scope(site)
            for step in ("batch", "extern", "0", "1"):
                job = f"{root}/job_104/step_{step}"
                self.assertEqual(unified.task_job(job+"/user/task_0/child",site), 104)
                self.assertIsNone(unified.task_job(job+"/slurm/task_0",site))
                self.assertIsNone(unified.task_job("/nested"+job+"/user/task_0",site))
                self.assertIsNone(unified.task_job(job+"/user",site))
        self.assertIsNone(unified.task_job(unified.scope(self.host)+"/job_1/step_0/user/task_0",self.shared))

    def test_enumeration_is_fail_closed(self):
        with TemporaryDirectory() as tmp, patch.object(unified,"ROOT",Path(tmp)):
            site=self.shared
            with self.assertRaises(RuntimeError):
                unified.tasks(site,3)
            root=Path(tmp)/unified.scope(site)[1:]
            root.mkdir(parents=True)
            (root/"cgroup.events").touch()
            (Path(tmp)/"cgroup.controllers").touch()
            self.assertEqual(unified.tasks(site,3),set())
            step=root/"job_3/step_batch"
            for rel, pid in (("slurm","8"),("user",""),("user/task_0","11"),("user/task_0/sub","16")):
                (step/rel).mkdir(parents=True)
                (step/rel/"cgroup.procs").write_text(pid)
            self.assertEqual(unified.tasks(site,3),{11,16})
            (step/"user/task_0/sub/cgroup.procs").unlink()
            with self.assertRaises(FileNotFoundError):
                unified.tasks(site,3)


if __name__=="__main__":
    unittest.main()
