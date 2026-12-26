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
        for path in (src/'slurm-conf', src/'admission', dst/'private', dst/'admission',
                     dst/'conf', src/'node/active', dst/'public'):
            path.mkdir(parents=True)
        for key, value in ((r,'BASE'), (access,'PRIVATE'), (access,'GATE'), (r,'EPOCH_FILE'),
                           (settings, 'EPOCH_FILE')):
            val = { 'BASE': dst, 'PRIVATE': dst/'private', 'GATE': dst/'admission/maintenance',
                    'EPOCH_FILE': dst/'public/epoch' }[value]
            stack.enter_context(patch.object(key,value,val))
        self.epoch='a'*32
        (src/'manifest.json').write_text(json.dumps(dict(cold=True,jobs=[],active=[],version='v',epoch=self.epoch)))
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
                patch.object(reset,'accounting_count',return_value=0):
            data=r.prepare(self.source,self.hash,'v')
            self.assertEqual(data['target_epoch'],'b'*32)
            with patch.object(reset,'sequence',return_value=2), self.assertRaises(ValueError):
                r.prepare(self.source,self.hash,'v')
            with patch.object(r.os,'chown'), patch.object(r.grp,'getgrnam'):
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

    def test_refuse_direct_or_active_snapshot(self):
        self.state['mode']='direct'
        with self.assertRaises(ValueError):
            r.record(self.source)
        self.state['mode']='scheduled'
        (self.source/'node/active/1').touch()
        with self.assertRaises(ValueError):
            r.record(self.source)
