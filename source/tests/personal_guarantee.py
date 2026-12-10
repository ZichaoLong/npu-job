"""One non-primary guarantee per UID and a one-shot, non-transferable preference."""
import unittest
import fixture
from policy_cases import Policy, req
from policy import ALL, GUARANTEE, count


def settle(policy):
    for _ in range(40):
        decision = policy.decide()
        if decision is None:
            return
        op, job, mask, _ = decision
        if op not in ("start", "loan", "promote"):
            raise AssertionError(decision)
        policy.allocate(job, mask, op == "loan")
    raise AssertionError("dispatch did not settle")


class PersonalGuarantee(unittest.TestCase):
    def test_sixteen_singles_idle_capacity_and_nine_card_newcomer(self):
        p = Policy(10)
        group = [req(p, n, 7, 1) for n in range(1,17)]
        settle(p)
        self.assertEqual(len(p.running()), 8)
        self.assertEqual([j.key for j in group if j.owns_round()], ["1"])
        self.assertEqual(sum(j.loan for j in group), 7)
        p.advance(70)
        self.assertEqual(sum(j.held for j in group), 8*60)
        self.assertEqual(sum(j.age for j in group), 4*60)
        newcomer = req(p, 20, 8, 9)
        op, job, mask, victims = p.decide()
        self.assertEqual((op, job, count(mask), len(victims)), ("reclaim", newcomer, 9, 1))
        self.assertTrue(victims[0].loan)

    def test_eight_pairs_and_two_users_with_eight_singles(self):
        for size, users in ((2, 1), (1, 2)):
            with self.subTest(size=size):
                p = Policy(100)
                for u in range(users):
                    for i in range(8):
                        req(p, 10*u+i+1, 20+u, size)
                    settle(p)
                self.assertEqual(sum(j.n for j in p.running()), 16)
                self.assertEqual(sum(j.owns_round() for j in p.running()), users)
                req(p, 40, 100, 1)
                op, _, _, victims = p.decide()
                self.assertEqual((op, len(victims), victims[0].loan), ("reclaim", 1, True))

    def test_prefer_persists_without_moving_time_or_devices_then_promotes_once(self):
        p = Policy(100)
        a = req(p, 101, 1, 1, fixed=1)
        settle(p)
        b = req(p, 108, 1, 2, fixed=6, tier=3)
        c = req(p, 109, 1, 1, fixed=8)
        settle(p)
        p.advance(3700)
        since, held, score = b.since, b.held, p.score(b)
        for choice in (b, c, b):
            p.prefer(choice)
            self.assertIsNone(p.decide())
            self.assertEqual((a.remaining, b.award, b.mask), (39600, -1, 6))
        self.assertEqual(p.score(b), score)
        p = Policy.load(p.dump())
        a,b,c = (p.jobs[key] for key in ("101","108","109"))
        self.assertEqual([j.key for j in p.jobs.values() if j.prefer_next], ["108"])
        p.release(a,False)
        self.assertEqual(p.decide(), ("promote",b,6,[]))
        p.allocate(b,6)
        self.assertEqual((b.prefer_next,b.since,b.held,b.remaining), (False,since,held,GUARANTEE[2]))
        p.advance(3710)
        p.allocate(b,6)
        self.assertEqual(b.remaining,GUARANTEE[2]-10)
        self.assertTrue(c.loan)

    def test_preference_cannot_overtake_a_peer_or_an_issued_handoff(self):
        p = Policy(100)
        p.offline = ALL ^ 3
        a = req(p, 1, 1, 1, fixed=1, tier=3)
        settle(p)
        b = req(p, 2, 1, 1, fixed=2, tier=3)
        settle(p)
        peer = req(p, 3, 2, 1, fixed=2, tier=3)
        peer.age = 6000
        p.prefer(b)
        p.release(a, False)
        op,j,m,victims = p.decide()
        self.assertEqual((op,j,m,victims), ("reclaim",peer,2,[b]))
        peer.intent = m
        p.request_return(b,peer.key)
        p.release(b,True)
        self.assertEqual(p.decide(), ("start",peer,2,[]))
        self.assertTrue(b.prefer_next)
        self.assertEqual(b.remaining,0)

    def test_owed_balance_outranks_preference_and_cannot_move_across_qos(self):
        p = Policy(100)
        a = req(p, 1, 1, 1, tier=3, fixed=1)
        settle(p)
        p.advance(220)
        high = req(p, 2, 6, 1, tier=1, fixed=1)
        self.assertEqual(p.decide(), ("reclaim",high,1,[a]))
        p.request_return(a,high.key)
        p.release(a,True)
        b = req(p, 3, 1, 1, tier=2, fixed=2)
        p.prefer(b)
        settle(p)
        self.assertTrue(b.loan and b.prefer_next)
        self.assertEqual(a.remaining,43200-120)
        p.release(high,False)
        settle(p)
        self.assertTrue(a.owns_round() and b.loan)
        p.advance(p.now+a.remaining)
        self.assertEqual(p.decide(), ("promote",b,2,[]))

    def test_dispatch_handoff_optout_and_primary_exemption(self):
        p = Policy(100)
        a = req(p, 1, 1, 1, fixed=1)
        a.state,a.mask = "starting",1
        b = req(p, 2, 1, 1, fixed=2, tier=3, backfill=False)
        owner = req(p, 3, 1, 1, fixed=4, tier=1)
        p.prefer(b)
        settle(p)
        self.assertEqual(owner.state,"running")
        self.assertEqual(b.state,"pending")
        p.allocate(a,1)
        self.assertTrue(a.owns_round() and b.prefer_next)
        self.assertIsNone(p.decide())
        p.release(a, False)
        self.assertEqual(p.decide(), ("start",b,2,[]))
        with self.assertRaises(ValueError):
            p.prefer(owner)
        p.release(b, False)
        self.assertFalse(any(j.prefer_next for j in p.jobs.values()))

    def test_own_committed_window_and_safe_short_fit_on_other_device(self):
        p = Policy(100)
        blocker = req(p, 1, 9, 1, fixed=1, tier=1, hard=400)
        settle(p)
        head = req(p, 2, 7, 2, fixed=3)
        self.assertIsNone(p.decide())
        self.assertEqual(head.reserved_mask,3)
        short = req(p, 3, 7, 1, fixed=4, hard=60)
        p.prefer(short)
        self.assertEqual(p.decide(),("start",short,4,[]))
        latest = short.last_formal_start
        self.assertEqual(latest,350)
        short.state,short.mask = "starting",4
        p.allocate(short,4,actual_start=latest+1)
        self.assertTrue(short.loan and short.prefer_next)
        p.release(blocker,False)
        # The earlier whole-set commitment survives the preference and late receipt.
        self.assertEqual(p.decide(),("start",head,3,[]))

    def test_old_checkpoints_and_acknowledgement_of_preferred_job(self):
        p=Policy(10)
        a=req(p,1,1,1)
        data=p.dump()
        data["jobs"][0].pop("prefer_next")
        p=Policy.load(data)
        a=p.jobs["1"]
        self.assertFalse(a.prefer_next)
        p.prefer(a)
        a.state,a.mask="starting",1
        self.assertTrue(Policy.load(p.dump()).jobs["1"].prefer_next)
        p.allocate(a,1)
        self.assertFalse(a.prefer_next)

    def test_idle_loan_leaves_room_for_user_to_resume_the_owed_job(self):
        p = Policy(100)
        a = req(p,1,1,1,fixed=1)
        settle(p)
        for k in range(2,9):
            req(p,k,1,1,fixed=1 << k)
        settle(p)
        high = req(p,10,9,1,tier=1,fixed=1)
        self.assertEqual(p.decide(),("reclaim",high,1,[a]))
        p.release(a,True)
        extra = req(p,11,1,1,fixed=2)
        settle(p)
        self.assertEqual(extra.state,"pending")
        p.release(high,False)
        self.assertEqual(p.decide(),("start",a,1,[]))


if __name__ == "__main__":
    unittest.main()
