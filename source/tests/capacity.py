"""Cross-check profile validation, native templates and policy at multiple sizes."""
import json
from pathlib import Path
import subprocess
import sys
import unittest

SOURCE = Path(__file__).resolve().parents[1]
BUNDLE = SOURCE / "bundle" if (SOURCE / "bundle").is_dir() else SOURCE.parent
PROFILE = (BUNDLE / "profile-standalone.json" if BUNDLE != SOURCE.parent
           else BUNDLE / "profiles/standalone.json")
sys.path[:0] = [str(SOURCE), str(BUNDLE)]
from settings import MAX_DEVICES, validate_site


class Capacity(unittest.TestCase):
    def test_inventory_rendering(self):
        import layout
        for capacity in (1, 4, 12, 24, MAX_DEVICES):
            with self.subTest(capacity=capacity):
                profile = json.loads(PROFILE.read_text())
                profile["site"].update(node="compute-test", cluster="test_pool", devices=capacity)
                files = layout.objects(SOURCE, profile, SOURCE.parent / "manuals/user.md")
                gres = files["/etc/slurm/gres.conf"]["content"].decode().splitlines()
                self.assertEqual(len(gres), capacity)
                high = capacity - 1
                self.assertIn(f"Type=id{high:02} File=/dev/davinci{high}", gres[-1])
                slurm = files["/etc/slurm/slurm.conf"]["content"].decode()
                self.assertIn("PartitionName=test_pool-interactive", slurm)
                self.assertIn(f"npu:id{high:02}:1", slurm)
                lua = files["/etc/slurm/job_submit.lua"]["content"].decode()
                self.assertIn(f"local capacity = {capacity}\n", lua)
                self.assertIn('local partition_name = "test_pool"', lua)
                subprocess.run([sys.executable, "-B", __file__, str(capacity)], check=True)

    def test_reject_unrepresentable_inventory(self):
        with self.assertRaises(ValueError):
            validate_site({})
        for size in (0, MAX_DEVICES + 1):
            with self.assertRaises(ValueError):
                validate_site({"devices": size})


def exercise(capacity):
    import settings
    settings.SITE.update(validate_site({"node": "test", "devices": capacity}))
    from policy import ALL, GUARANTEE, Job, Policy, ids, public_rules
    p = Policy()
    bit = 1 << (capacity - 1)
    job = Job("1", 1, 3, 1, 0, fixed=bit)
    p.submit(job)
    assert p.decide()[:3] == ("start", job, bit)
    p.allocate(job, bit)
    request = Job("2", 2, 1, capacity, 0)
    p.submit(request)
    assert p.decide() == ("reclaim", request, ALL, [job])
    assert ids(bit) == [capacity - 1]
    assert len(public_rules()["guarantees"]) == capacity
    if capacity >= 9:
        assert GUARANTEE[capacity] == 2400
    # Compare many single-device holders including the highest bit.
    p = Policy()
    for i in range(capacity):
        job = Job(str(i + 1), i, 3, 1, 0, fixed=1 << i)
        p.submit(job)
        p.allocate(job, job.fixed)
    request = Job("100", capacity + 1, 1, capacity, 0)
    p.submit(request)
    op, _, mask, holders = p.decide()
    assert op == "reclaim" and mask == ALL and len(holders) == capacity


if __name__ == "__main__":
    exercise(int(sys.argv[1]))
