"""个人限额、有效队龄和卡时的离线参照。运行 python3 check_queue.py -v。"""

import math
import unittest
from dataclasses import dataclass


@dataclass
class Job:
    job_id: int
    index: int = 0
    tier: int = 2
    cards: int = 1
    state: str = "pending"
    entered: float = 0
    age: float = 0


class UserQueue:
    """一个用户跨全部 QoS 的事件序列，时间单位为小时。"""

    def __init__(self):
        self.jobs = []
        self.hours = 0
        self.usage = 0

    def submit(self, *jobs):
        if len(self.jobs) + len(jobs) > 32:
            raise ValueError("已达未结束作业上限")
        for job in jobs:
            job.entered = self.hours
        self.jobs.extend(jobs)

    def aging(self):
        ordinary = (j for j in self.jobs if j.state in ("pending", "loan"))
        return sorted(ordinary, key=lambda j: (j.entered, j.job_id, j.index))[:4]

    def running(self):
        return [j for j in self.jobs if j.state in ("running", "loan", "saving")]

    def start(self, job, *, loan=False):
        if job.state not in ("pending", "restore") or len(self.running()) >= 8:
            return False
        job.state = "loan" if loan else "running"
        return True

    def advance(self, hours):
        for job in self.aging():
            job.age += hours
        rate = math.log(2) / 12
        cards = sum(j.cards for j in self.running())
        self.usage = self.usage * math.exp(-rate * hours) - cards * math.expm1(-rate * hours) / rate
        self.hours += hours

    def requeue(self, job, *, destination):
        if destination == "ordinary":
            job.entered, job.age = self.hours, 0
        job.state = "restore" if destination == "restore" else "pending"


def score(age, usage, cards):
    return age + 6 / (1 + usage / 16) - cards / 8


class QueueChecks(unittest.TestCase):
    def test_eight_running_four_aging_one_frozen(self):
        queue = UserQueue()
        running = [Job(i) for i in range(8)]
        pending = [Job(10 + i, tier=3, age=0.25) for i in range(5)]
        queue.submit(*running, *pending)
        for job in running:
            self.assertTrue(queue.start(job))
        queue.advance(1)
        self.assertEqual([j.age for j in pending], [1.25] * 4 + [0.25])
        self.assertFalse(queue.start(pending[0]))
        queue.jobs.remove(running[0])
        self.assertTrue(queue.start(pending[0]))
        self.assertEqual(queue.aging(), pending[1:])
        queue.advance(0.5)
        self.assertEqual(pending[-1].age, 0.75)

    def test_submission_cap_counts_array_elements_across_tiers(self):
        queue = UserQueue()
        queue.submit(*(Job(41, index=i, tier=2) for i in range(31)))
        with self.assertRaises(ValueError):
            queue.submit(Job(42, index=0, tier=3), Job(42, index=1, tier=3))
        self.assertEqual(len(queue.jobs), 31)
        last = Job(43, tier=3)
        queue.submit(last)
        queue.start(last)
        queue.requeue(last, destination="restore")
        with self.assertRaises(ValueError):
            queue.submit(Job(44))
        self.assertEqual(len(queue.jobs), 32)

    def test_eligible_order_ties_and_pauses(self):
        queue = UserQueue()
        ordinary = [Job(2, index=i) for i in (0, 1, 2, 3, 4)]
        held, dependent, restore = (Job(i, state=s) for i, s in
                                    [(1, "hold"), (3, "dependency"), (4, "restore")])
        queue.submit(held, dependent, restore, *reversed(ordinary))
        queue.advance(1)
        self.assertEqual(queue.aging(), ordinary[:4])
        ordinary[0].state = "hold"
        queue.advance(2)
        self.assertEqual([j.age for j in ordinary], [1, 3, 3, 3, 2])
        self.assertEqual([held.age, dependent.age, restore.age], [0, 0, 0])

    def test_backfill_can_start_without_an_aging_slot(self):
        queue = UserQueue()
        first = [Job(i) for i in range(4)]
        later = Job(9)
        queue.submit(*first, later)
        queue.advance(1)
        self.assertEqual(later.age, 0)
        self.assertTrue(queue.start(later, loan=True))
        queue.advance(1)
        self.assertEqual(later.age, 0)
        self.assertEqual(queue.aging(), first)

    def test_loan_return_preserves_age_and_formal_round_resets_it(self):
        queue = UserQueue()
        job = Job(12, cards=4)
        queue.submit(job)
        queue.advance(1)
        queue.start(job, loan=True)
        queue.advance(2)
        queue.requeue(job, destination="loan_return")
        self.assertEqual((job.entered, job.age), (0, 3))
        self.assertGreater(queue.usage, 0)
        queue.start(job)
        queue.advance(3)
        queue.requeue(job, destination="ordinary")
        self.assertEqual((job.entered, job.age), (6, 0))

    def test_saving_counts_until_release_and_promotion_reuses_slot(self):
        queue = UserQueue()
        jobs = [Job(i) for i in range(8)]
        waiting = Job(99, state="restore")
        queue.submit(*jobs, waiting)
        for job in jobs:
            self.assertTrue(queue.start(job, loan=True))
        jobs[0].state = "running"
        jobs[1].state = "saving"
        self.assertFalse(queue.start(waiting))
        queue.requeue(jobs[1], destination="restore")
        self.assertTrue(queue.start(waiting))
        self.assertEqual(len(queue.running()), 8)

    def test_live_usage_and_twelve_hour_decay(self):
        whole, pieces = UserQueue(), UserQueue()
        for queue in (whole, pieces):
            job = Job(7, cards=4)
            queue.submit(job)
            queue.start(job)
        whole.advance(2)
        for _ in range(8):
            pieces.advance(0.25)
        self.assertAlmostEqual(whole.usage, pieces.usage)
        self.assertGreater(whole.usage, 7)
        self.assertLess(whole.usage, 8)
        used = whole.usage
        whole.jobs.clear()
        whole.advance(12)
        self.assertAlmostEqual(whole.usage, used / 2)

    def test_fairness_examples(self):
        newcomer = score(0, 0, 0)
        self.assertLess(score(1, 32, 0), newcomer)
        self.assertGreater(score(5, 32, 0), newcomer)
        self.assertEqual(score(0, 0, 8), newcomer - 1)


if __name__ == "__main__":
    unittest.main()
