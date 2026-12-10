import itertools
import math
from pathlib import Path
import random
import sys
import unittest

import fixture
from policy import ALL, GUARANTEE, Job, Policy, ids

def req(p,key,uid,n,tier=2,**options):
    j=Job(str(key),uid,tier,n,p.now,**options)
    p.submit(j)
    return j

def launch(p,j,mask,loan=False):
    p.allocate(j,mask,loan)
    return j

class PolicyContract(unittest.TestCase):
    def test_second_launching_loan_keeps_original_window(self):
        p=Policy()
        block=launch(p,req(p,1,1,2,fixed=192,hard=720),192)
        head=req(p,2,2,8,fixed=255)
        p.advance(3)
        four=launch(p,req(p,3,1,4,fixed=15,hard=720),15,True)
        p.advance(6)
        two=req(p,4,1,2,fixed=48,hard=720)
        two.state,two.mask,two.loan="starting",48,True
        self.assertEqual(p.reservation(head,ALL),(255,720))
        self.assertIsNone(p.decide())
        self.assertTrue(four.loan)
        two.loan=False
        self.assertEqual(p.reservation(head,ALL),(255,726))
        self.assertEqual(block.state,"running")
    def test_boundaries_all_counts_and_tiers(self):
        for tier,n in itertools.product((2,3),range(1,17)):
            p=Policy()
            mask=(1<<n)-1
            j=launch(p,req(p,1,1,n,tier,fixed=mask),mask)
            peer=req(p,2,2,n,tier,fixed=mask)
            p.advance(GUARANTEE[n]-1)
            self.assertIsNone(p.decide())
            p.advance(GUARANTEE[n])
            self.assertEqual(p.decide(),("reclaim",peer,mask,[j]))
            p.advance(GUARANTEE[n]+1)
            self.assertEqual(j.borrowed,n)
    def test_recovery_and_budgets(self):
        p=Policy()
        a=launch(p,req(p,1,1,8,hard=7200),255)
        p.advance(3)
        b=launch(p,req(p,2,2,8),65280)
        p.advance(180)
        high=req(p,3,3,16,1)
        op,_,_,victims=p.decide()
        self.assertEqual((op,set(j.key for j in victims)),("reclaim",{"1","2"}))
        for v in victims: p.request_return(v,"3")
        p.advance(299)
        deadline=a.deadline
        p.request_return(a,"3")
        self.assertEqual(a.deadline,deadline)
        p.advance(300)
        for v in victims: p.release(v,True)
        self.assertEqual((a.remaining,a.budget(),b.remaining),(3300,6900,3303))
        self.assertLess(p.order(a),p.order(b))
        del p.jobs[high.key]
        self.assertIs(p.decide()[1],a)
        launch(p,a,255)
        p.advance(900)
        self.assertEqual((a.remaining,a.budget()),(2700,6300))
        cap=Policy()
        short=launch(cap,req(cap,5,4,4,hard=5402),15)
        cap.advance(5400)
        cap.request_return(short,"6")
        self.assertEqual(short.deadline,5402)
        cap.advance(5402)
        cap.release(short,True)
        self.assertNotIn(short.key,cap.jobs)
    def test_recovery_loan_and_promotion(self):
        p=Policy()
        block=launch(p,req(p,1,1,2,fixed=192,hard=3600),192)
        head=req(p,2,2,8,fixed=255)
        p.advance(300)
        four=req(p,3,3,4,fixed=15,hard=7200)
        p.advance(301)
        two=req(p,4,4,2,fixed=48)
        while (dec:=p.decide()):
            op,j,mask,v=dec
            self.assertEqual(op,"loan")
            launch(p,j,mask,True)
        self.assertTrue(four.loan and two.loan)
        age=four.age
        p.advance(1900)
        self.assertEqual(four.age,age+1599)
        self.assertEqual(four.remaining,0)
        del p.jobs[head.key]
        while (dec:=p.decide()):
            op,j,mask,_=dec
            self.assertEqual(op,"promote")
            since=j.since
            held=j.held
            launch(p,j,mask)
            self.assertEqual((j.held,j.since),(held,since))
        self.assertEqual(four.remaining,10800)
        self.assertLess(four.budget(),7200)
        p.advance(1901)
        self.assertEqual(four.remaining,10799)
    def test_opt_out_and_short_fit(self):
        p=Policy()
        launch(p,req(p,1,1,2,hard=3600,fixed=192),192)
        head=req(p,2,2,8,fixed=255)
        p.advance(5)
        off=req(p,3,3,4,hard=100,backfill=False,fixed=15)
        fit=req(p,4,4,2,hard=100,fixed=48)
        op,j,m,_=p.decide()
        self.assertEqual((op,j,m),("start",fit,48))
        launch(p,j,m)
        self.assertIsNone(p.decide())
        self.assertEqual(off.state,"pending")
    def test_ordinary_rounds_and_recovery(self):
        p=Policy()
        a=req(p,1,1,16,3); b=req(p,2,2,16,3)
        for j,k in ((a,b),(b,a),(a,b)):
            self.assertIs(p.decide()[1],j)
            launch(p,j,ALL)
            p.advance(p.now+2405)
            self.assertEqual(p.decide(),("reclaim",k,ALL,[j]))
            k.intent=ALL
            p.request_return(j,k.key)
            p.release(j,True)
            self.assertEqual((j.age,j.state,j.remaining),(0,"pending",0))
    def test_owner_wait_and_specific_unobtainable(self):
        p=Policy()
        a=launch(p,req(p,1,1,1,3,fixed=64),64)
        b=launch(p,req(p,2,2,1,fixed=128),128)
        j=req(p,3,3,2,fixed=192)
        self.assertIsNone(p.decide())
        self.assertEqual(a.state,"running")
        high=req(p,4,4,2,1,mode="wait",fixed=192)
        self.assertIsNone(p.decide())
        high.mode="preempt"
        self.assertEqual(p.decide()[3],[a,b])
    def test_limits_and_scores(self):
        p=Policy()
        # Primary allocations consume running slots without earning ordinary queue age.
        for i in range(8):launch(p,req(p,i,7,1,tier=1),1<<i)
        for i in range(8,32):req(p,i,7,1)
        with self.assertRaises(ValueError):req(p,32,7,1)
        self.assertEqual(len(p.aging()),4)
        self.assertIsNone(p.decide())
        p.advance(3600)
        self.assertEqual([p.jobs[str(i)].age for i in range(8,13)],[3600]*4+[0])
        q=Policy()
        a=req(q,1,4,1);b=req(q,2,5,1)
        q.usage[4]=32
        a.age=3600;self.assertLess(q.score(a),q.score(b))
        a.age=5*3600;self.assertGreater(q.score(a),q.score(b))
        q.advance(43200);self.assertAlmostEqual(q.usage[4],16)
        i=req(q,3,4,1,interactive=True)
        with self.assertRaisesRegex(ValueError, "3"):
            req(q,4,4,1,interactive=True)
        self.assertEqual(q.score(i),q.score(a)-a.age/3600)
    def test_minimal_victim_combinations_independent(self):
        rng=random.Random(8013)
        for case in range(300):
            p=Policy()
            pool=list(range(16));rng.shuffle(pool)
            while pool:
                n=min(len(pool),rng.choice((1,1,2,3,4)))
                mask=sum(1<<pool.pop() for _ in range(n))
                v=launch(p,req(p,len(p.jobs)+1,100+len(p.jobs),n,rng.choice((2,3))),mask,rng.choice((True,False)))
                v.remaining=rng.choice((0,120));v.cuts=rng.choice((0,1,2));v.borrowed=rng.choice((12,980));v.since=rng.randrange(100)
            r=req(p,99,5,rng.randrange(1,17),1)
            _,victims=p.proposal(r,ALL,True)
            vs=p.running()
            options=[]
            for n in range(1,len(vs)+1):
                for group in itertools.combinations(vs,n):
                    sizes=sum(v.n for v in group)
                    if sizes<r.n or any(sizes-v.n>=r.n for v in group):continue
                    classes=tuple(sum(v.tier==t and ("loan" if v.loan else "guarantee" if v.remaining else "extension")==c for v in group)
                                  for t in (2,3) for c in ("guarantee","extension","loan"))
                    prot=[v for v in group if not v.loan and v.remaining]
                    key=(classes,sorted([v.cuts for v in prot],reverse=True),-sum(v.borrowed for v in group if not v.loan and not v.remaining),
                         sizes-r.n,sorted(v.since for v in prot),sorted(int(v.key) for v in group))
                    options.append((key,group))
            self.assertEqual([v.key for v in victims],[v.key for v in min(options,key=lambda o:o[0])[1]])
if __name__=="__main__":unittest.main(verbosity=2)
