"""Contract tests for credited backfill and confirmed interactive deferrals."""
import unittest
from pathlib import Path
import sys
import fixture
from policy import ALL, Job, Policy


class InteractivePolicy(unittest.TestCase):
    def request(self,p,key,uid,n=1,**kwargs):
        j=Job(str(key),uid,3,n,p.now,**kwargs)
        p.submit(j)
        return j

    def test_multi_script_and_restart_receipt(self):
        p=Policy(100)
        p.offline=ALL ^ 3
        a=self.request(p,1,1,fixed=1)
        b=self.request(p,2,2,fixed=2)
        i=self.request(p,3,3,2,interactive=True)
        op,job,mask,_=p.decide()
        self.assertEqual((op,job,mask),("start",i,3))
        self.assertEqual([x["job"] for x in i.pending_deferrals], ["1","2"])
        i.state,i.mask="starting",mask
        p=Policy.load(p.dump())
        i=p.jobs["3"]
        self.assertEqual(len(p.allocate(i,mask,actual_start=105)),2)
        self.assertEqual(p.allocate(i,mask,actual_start=105),[])
        for job in ("1","2"):
            self.assertEqual(p.jobs[job].deferrals,[{"uid":3,"job":"3","at":105}])

    def test_lifetime_and_rolling_cap(self):
        p=Policy(90000)
        p.offline=ALL ^ 1
        s=self.request(p,1,10)
        s.deferrals=[dict(at=3601,uid=8,job="30"),dict(at=89900,uid=8,job="31")]
        a=self.request(p,2,8,interactive=True)
        b=self.request(p,3,9,interactive=True)
        self.assertIs(p.decide()[1],b)
        p.release(b,False)
        self.assertIs(p.decide()[1],s)
        p.advance(90001)
        self.assertIs(p.decide()[1],a)
        p.allocate(a,1)
        p.release(a,False)
        p.allocate(s,1)
        p.advance(p.now+50000)
        p.release(s,True)
        p.advance(p.now+86401)
        self.request(p,4,9,interactive=True)
        self.assertEqual(len(s.deferrals),3)
        # Equalise normal fairness to exercise the lifetime cap.
        s.age=100000
        self.assertIs(p.decide()[1],s)

    def test_free_placement_and_earlier_reservation(self):
        p=Policy()
        p.offline=ALL ^ 3
        s=self.request(p,1,1,fixed=1)
        i=self.request(p,2,2,interactive=True)
        _,j,mask,_=p.decide()
        self.assertIs(j,i)
        self.assertEqual(mask,2)
        self.assertEqual(i.pending_deferrals,[])
        p.offline=ALL ^ 1
        s.reserved_since,s.reserved_mask=0,1
        self.assertIs(p.decide()[1],i)

    def test_loan_age_and_promotion(self):
        p=Policy()
        s=self.request(p,1,1)
        for k in range(2,7):
            self.request(p,k,1)
        p.advance(1200)
        p.allocate(s,1,True)
        p.advance(3000)
        self.assertEqual((s.age,s.held,len(p.aging())),(3000,1800,4))
        self.assertEqual(p.jobs["5"].age,0)
        p.allocate(s,1)
        p.advance(3060)
        self.assertEqual((s.age,s.remaining,p.jobs["5"].age),(3000,43140,60))

    def test_abandoned_and_unconfirmed_decisions_do_not_spend_quota(self):
        p=Policy()
        p.offline=ALL ^ 1
        script=self.request(p,1,1)
        terminal=self.request(p,2,2,interactive=True)
        self.assertIs(p.decide()[1],terminal)
        script.eligible=False
        self.assertIs(p.decide()[1],terminal)
        self.assertEqual(terminal.pending_deferrals,[])
        script.eligible=True
        self.assertIs(p.decide()[1],terminal)
        terminal.state,terminal.mask="starting",1
        reloaded=Policy.load(p.dump())
        reloaded.release(reloaded.jobs["2"],False)
        self.assertEqual(reloaded.jobs["1"].deferrals,[])

    def test_affected_script_at_limit_uses_ordinary_order(self):
        p=Policy(100)
        p.offline=ALL ^ 3
        a=self.request(p,1,1,fixed=1)
        b=self.request(p,2,2,fixed=2)
        b.deferrals=[dict(uid=i,job=str(10+i),at=20) for i in range(3)]
        self.request(p,3,3,2,interactive=True)
        self.assertIs(p.decide()[1],a)
        self.assertEqual(a.deferrals,[])

    def test_front_job_recalls_before_promotion(self):
        for hard in (-1,7200):
            p=Policy()
            p.offline=ALL ^ 255
            for key,mask,limit in [(1,12,3600),(2,240,9000)]:
                j=self.request(p,key,key,bin(mask).count("1"),fixed=mask,hard=limit)
                p.allocate(j,mask)
            a=self.request(p,3,3,4)
            p.advance(1)
            b=self.request(p,4,4,2,fixed=3,backfill=False)
            p.advance(2)
            c=self.request(p,5,5,2,fixed=3,hard=hard)
            op,j,mask,_=p.decide()
            self.assertEqual((op,j),("loan",c))
            p.allocate(j,mask,True)
            p.advance(120)
            p.release(p.jobs["2"],False)
            op,j,mask,_=p.decide()
            self.assertEqual((op,j),("start",a))
            p.allocate(j,mask)
            self.assertEqual(p.decide(),("reclaim",b,3,[c]))

if __name__=="__main__":
    unittest.main()
