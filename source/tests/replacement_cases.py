"""Replacement checks with isolated ledgers, no root, no system service."""
import contextlib
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import fixture
import recovery as r
import reset
import access
import settings


class Replacement(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.root = root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.source = src = root/'source'
        self.target = dst = root/'target'
        for path in (src/'slurm-conf', src/'admission', dst/'private', dst/'admission/tickets',
                     dst/'conf', src/'node/active', dst/'public'):
            path.mkdir(parents=True)
        for key, value in ((r,'BASE'), (access,'PRIVATE'), (access,'GATE'), (r,'EPOCH_FILE'),
                           (settings, 'EPOCH_FILE')):
            val = { 'BASE': dst, 'PRIVATE': dst/'private', 'GATE': dst/'admission/maintenance',
                    'EPOCH_FILE': dst/'public/epoch' }[value]
            stack.enter_context(patch.object(key,value,val))
        self.epoch='a'*32
        (src/'manifest.json').write_text(json.dumps(dict(cold=True,portable=True,jobs=[],active=[],version='v',epoch=self.epoch)))
        (src/'admission/access').write_text('scheduled\n')
        (src/'accounting.sql').write_text('synthetic')
        for f in (src/'jobs.sqlite',dst/'private/jobs.sqlite'):
            with contextlib.closing(sqlite3.connect(f)) as db:
                db.execute("create table event(kind text)")
                db.execute("create table state(id integer, data text)")
                db.execute("insert into state values(1,?)",(json.dumps(dict(jobs=[],usage={})),))
                db.commit()
        self.state=dict(mode='scheduled',roster={},applied={},require_shared=False,frozen=True)
        stack.enter_context(patch.object(access,'read',return_value=self.state))
        stack.enter_context(patch.object(r,'identities',return_value={'identity':1}))
        stack.enter_context(patch.object(reset,'schema'))
        self.hash=r.record(src)

    def verify(self, sha=None, user=1, version='v'):
        return r.validate(self.source,sha or self.hash,self.target,self.target/'conf',{'identity':user},version)

    def test_exact_fingerprint_version_and_identity(self):
        self.assertEqual(self.verify()['epoch'],self.epoch)
        for opts in (dict(sha='f'*64),dict(user=2),dict(version='v2')):
            with self.assertRaises(ValueError):
                self.verify(**opts)

    def test_reject_tamper_and_link(self):
        with self.assertRaises(ValueError):
            (self.source/'accounting.sql').write_text('changed')
            self.verify()
        with self.assertRaises(ValueError):
            (self.source/'bad').symlink_to('accounting.sql')
            r.record(self.source)

    def test_reject_target_history(self):
        with contextlib.closing(sqlite3.connect(self.target/'private/jobs.sqlite')) as db:
            db.execute("insert into event values('submit')")
            db.commit()
        with self.assertRaisesRegex(ValueError,'not empty'):
            self.verify()

    def test_lease_or_config_drift(self):
        (self.target/'grants').mkdir()
        f=self.target/'grants/15'
        f.touch()
        with self.assertRaisesRegex(ValueError,'leases'):
            self.verify()
        f.unlink()
        (self.target/'conf/slurm.conf').touch()
        with self.assertRaisesRegex(ValueError,'configuration'):
            self.verify()

    def test_epoch_and_pending_fence(self):
        r.EPOCH_FILE.write_text('b'*32)
        with patch.object(r,'validate',return_value=self.verify()), patch.object(reset,'sequence',return_value=1), \
                patch.object(reset,'accounting_count',return_value=0), patch.object(reset,'sql',return_value='0'):
            ticket=self.target/'admission/tickets/1'
            ticket.touch()
            with self.assertRaisesRegex(ValueError,'tickets'):
                r.prepare(self.source,self.hash,'v')
            ticket.unlink()
            with patch.object(reset,'sql',return_value='1'),self.assertRaisesRegex(ValueError,'prior activity'):
                r.prepare(self.source,self.hash,'v')
            data=r.prepare(self.source,self.hash,'v')
            self.assertEqual(data['target_epoch'],'b'*32)
            with patch.object(reset,'sequence',return_value=2), self.assertRaises(ValueError):
                r.prepare(self.source,self.hash,'v')
            with patch.object(r.os,'fchown'), patch.object(r.grp,'getgrnam',return_value=type('Group',(),{'gr_gid':1})):
                r.begin(self.hash)
            with patch.object(access,'marker',return_value='scheduled'):
                self.assertFalse(access.scheduled())
            with self.assertRaises(ValueError):
                r.prepare(self.source,self.hash,'v')
            with patch.object(access,'store'):
                r.finish(data)
            self.assertTrue(access.GATE.is_file())
            self.assertEqual(settings.current_epoch(),self.epoch)
            self.assertFalse((access.PRIVATE/'replacement.pending').exists())

    def test_replacement_does_not_weaken_local_protection(self):
        for snapshot, current in ((True,False),(False,True)):
            with patch.object(access,'read',side_effect=[dict(offline=1,require_shared=snapshot),
                                                       dict(offline=2,require_shared=current)]):
                self.assertEqual(r.target_control(self.source),dict(offline=3,require_shared=True,frozen=True))

    def test_refuse_direct_or_active_snapshot(self):
        self.state['mode']='direct'
        with self.assertRaises(ValueError):
            r.record(self.source)
        self.state['mode']='scheduled'
        (self.source/'node/active/1').touch()
        with self.assertRaises(ValueError):
            r.record(self.source)

    def test_existing_gate_and_interrupted_import(self):
        with patch.object(r.os, 'fchown'), patch.object(r.grp, 'getgrnam',return_value=type('Group',(),{'gr_gid':1})):
            access.GATE.write_text("external")
            with self.assertRaises(FileExistsError):
                r.begin(self.hash)
            self.assertEqual(access.GATE.read_text(),"external")
            self.assertFalse((access.PRIVATE/'replacement.pending').exists())
            access.GATE.unlink()
            r.begin(self.hash)
            with self.assertRaises(ValueError):
                r.verify_import(self.source, {}, "bad")
            self.assertTrue((access.PRIVATE/'replacement.pending').exists())
            self.assertTrue(access.GATE.exists())

    def test_no_loss_of_later_ledger(self):
        src, dst = self.source/'jobs.sqlite', self.target/'private/jobs.sqlite'
        r.verify_prefix(src, dst)
        with contextlib.closing(sqlite3.connect(dst)) as db:
            db.execute("insert into event values('submit')")
            db.commit()
        with self.assertRaisesRegex(ValueError,'newer'):
            r.verify_prefix(src, dst)

    def test_heartbeat_on_a_fully_paused_target(self):
        src, dst = self.source/'jobs.sqlite', self.target/'private/jobs.sqlite'
        for f in (src,dst):
            with contextlib.closing(sqlite3.connect(f)) as db:
                db.execute('drop table event')
                db.execute('create table event(seq integer primary key, at real, kind text, job text, data text)')
                db.execute("insert into event values(1,1,'release','1','{}')")
                db.commit()
        self.assertIsNone(r.verify_prefix(src,dst))
        with contextlib.closing(sqlite3.connect(dst)) as db:
            data=dict(groups={},reservations={},idle={'drained':1,'paused':r.SITE['devices']-1})
            db.execute("insert into event values(2,2,'observation','-',?)",(json.dumps(data),))
            db.commit()
            self.assertEqual(r.verify_prefix(src,dst)['count'],1)
            for bad in [dict(data,groups={'waiting':1}),dict(data,idle={'paused':1}),dict(data,idle={'no_demand':r.SITE['devices']})]:
                db.execute("update event set data=? where seq=2",(json.dumps(bad),))
                db.commit()
                with self.assertRaisesRegex(ValueError,'activity'):
                    r.verify_prefix(src,dst)
            db.execute("update event set data=? where seq=2",(json.dumps(data),))
            db.execute("insert into event values(3,3,'submit','8','{}')")
            db.commit()
            with self.assertRaisesRegex(ValueError,'newer'):
                r.verify_prefix(src,dst)

    def test_diverged_native_steps_even_with_equal_job_counts(self):
        import subprocess
        def cols(query):
            self.assertIn('information_schema.columns',query)
            if reset.JOB in query:
                return 'job_db_inx\nmod_time\nid_user'
            return 'job_db_inx\nid_step\nstep_het_comp'
        user=[b'a']
        def stream(args,stdout,**kw):
            self.assertNotIn('`mod_time`',args[-1])
            stdout.write((user[0] if '`id_user`' in args[-1] else b'b')*64+b'\n')
        with patch.object(reset,'accounting_count',return_value=3), patch.object(reset,'sql',side_effect=cols), \
                patch.object(subprocess,'run',side_effect=stream):
            meta=dict(accounting=3,job_tables=r.native_history())
            r.compare_history(meta)
            user[0]=b'c'
            with self.assertRaisesRegex(ValueError,'divergent'):
                r.compare_history(meta)
            user[0]=b'?'
            with self.assertRaisesRegex(ValueError,'invalid native'):
                r.compare_history(meta)

    def test_gate_conflict_refused_before_any_import(self):
        access.GATE.touch()
        with self.assertRaisesRegex(ValueError,'existing maintenance'):
            r.same_epoch(self.source, self.hash, 'v')
