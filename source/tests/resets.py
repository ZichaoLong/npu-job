"""Reset fences and identity checks. No system services or real databases."""
from argparse import Namespace
import contextlib
import json
from pathlib import Path
import sqlite3
import struct
import shutil
import tempfile
import unittest
from unittest.mock import patch, Mock

import fixture
import cli
import node
import reset as r
import reporting
import settings


class Reset(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.root = root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        for key, name in (("PRIVATE","private"), ("GATE","gate"), ("ARCHIVES","archives"),
                          ("JOURNAL","private/reset.json"), ("CTLD","ctld"), ("LEDGER","private/jobs.sqlite")):
            stack.enter_context(patch.object(r,key,root/name))
        r.PRIVATE.mkdir()
        r.CTLD.mkdir()
        stack.enter_context(patch.object(settings, "EPOCH_FILE", root/"epoch"))
        self.info = dict(next_id=407, submissions=7)
        self.args = Namespace(hold=True,trial=False,apply=r.fingerprint(self.info)[:24])

    def test_fresh_controller_regenerates_clustername_and_has_no_recovery_inputs(self):
        old = self.root/"old"
        old.mkdir()
        (old/"controller").mkdir()
        for name in ("assoc_usage","clustername","part_state","job_state","job_state.old","dbd.messages"):
            (old/"controller"/name).write_text(name)
        for name in ("node","spool"):
            (old/name).mkdir()
        with patch.object(r,"SPOOL",self.root/"spool"), patch.object(r,"EPOCH_FILE",self.root/"epoch"), \
                patch.object(r.os,"chown"), patch.object(r,"copy",shutil.copy2), patch.object(r.subprocess,"run"):
            r.replace_state(old,"a"*32,True)
        self.assertEqual([p.name for p in r.CTLD.iterdir()],["part_state"])
        self.assertEqual(settings.current_epoch(),"a"*32)

    def test_native_header(self):
        path = r.CTLD/"job_state"
        for seq in (0,1,2,407):
            path.write_bytes(struct.pack(">I17sHQIQ",17,b"PROTOCOL_VERSION",0x2c00,1234,seq,0))
            self.assertEqual(r.sequence(path), max(1,seq))
        path.write_bytes(b"bad")
        with self.assertRaises(ValueError):
            r.sequence(path)

    def test_preflight_changes_do_not_stop_services(self):
        with patch.object(r,"private_root"), patch.object(r,"snapshot",return_value=dict(next_id=408)), \
                patch.object(r,"stop") as stop, self.assertRaisesRegex(ValueError,"state changed"):
            r.apply(self.args,None,self.info,None)
        self.assertFalse(r.GATE.exists() or r.JOURNAL.exists())
        stop.assert_not_called()

    def test_archive_integrity(self):
        d = r.ARCHIVES/r.archive_id()
        d.mkdir(mode=0o700,parents=True)
        r.store(d/"manifest.json",{"site":self.info})
        (d/"file").write_text("one")
        r.store(d/"checksums.json",r.files(d))
        with patch.object(Path,"stat",autospec=True,side_effect=self.owner_stat()):
            self.assertEqual(r.verify(d)["site"],self.info)
            (d/"file").write_text("two")
            with self.assertRaisesRegex(ValueError,"checksum"):
                r.verify(d)
        with self.assertRaises(ValueError):
            r.verify(d/"..")

    @staticmethod
    def owner_stat():
        stat = Path.stat
        def owned(path,*args,**kwargs):
            result = stat(path,*args,**kwargs)
            return Mock(st_uid=0,st_mode=result.st_mode)
        return owned

    def test_interruption_restores_only_before_open(self):
        tx = dict(phase="switching", archive=r.archive_id(), epoch="a"*32, stage="npu_restore_"+"c"*24)
        r.publish(r.GATE,r.BLOCKED+"\n")
        original = dict(self.info, settings={}, epoch="initial")
        with patch.object(r,"verify",return_value=dict(site=original)), patch.object(r,"policy_snapshot",return_value={}), \
                patch.object(r,"stop"), patch.object(r,"restart"), patch.object(r,"replace_state") as files, \
                patch.object(r,"sql"), patch.object(r,"import_data") as data, patch.object(r,"validate",return_value=original):
            r.recover(tx,None)
            files.assert_called_once_with(r.ARCHIVES/tx["archive"],"initial",False)
            self.assertEqual(r.read(r.JOURNAL)["phase"],"restored")
            self.assertEqual(r.gate(),r.BLOCKED)
            tx["phase"]="opening"
            r.remove(r.GATE)
            r.recover(tx,None)
            self.assertFalse(r.JOURNAL.exists())
            data.assert_called_once()
            tx["phase"]="switching"
            with self.assertRaisesRegex(ValueError,"missing"):
                r.recover(tx,None)
            data.assert_called_once()

    def test_unknown_tables_block_reset(self):
        answer = "\n".join(name+"\tInnoDB" for name in r.TABLES)
        for value in (answer+"\nforeign_jobs\tInnoDB",answer.replace("InnoDB","MyISAM")):
            with patch.object(r,"sql",return_value=value), self.assertRaisesRegex(ValueError,"schema"):
                r.schema("example")

    def test_reject_foreign_receipts_and_deadlines(self):
        settings.EPOCH_FILE.write_text("b"*32)
        with self.assertRaises(RuntimeError):
            node.check_epoch(dict(uid=1, job=1))
        with patch.object(node,"NODE",self.root):
            (self.root/"stops").mkdir()
            (self.root/"released").mkdir()
            (self.root/"active").mkdir()
            node.save_deadline(1,0,60)
            node.write(self.root/"released/1-0",dict(job=1,uid=1,gen=0,sluid="abc",epoch="b"*32))
            settings.EPOCH_FILE.write_text("a"*32)
            with self.assertRaises(RuntimeError):
                node.save_deadline(1,0,300)
            with self.assertRaises(RuntimeError):
                node.release_record(1,1,0,"abc",None,False)

    def test_run_history_uses_ack_and_real_starts(self):
        with contextlib.closing(sqlite3.connect(":memory:")) as db:
            db.execute("CREATE TABLE event (seq INTEGER PRIMARY KEY, at REAL, kind TEXT, job TEXT, data TEXT)")
            def log(at, kind, key="12_1", **data):
                db.execute("INSERT INTO event(at,kind,job,data) VALUES(?,?,?,?)",(at,kind,key,json.dumps(data)))
            log(0,"submit",uid=1001)
            log(1,"dispatch",generation=0)
            log(3,"dispatch",generation=0)
            log(5,"start",mask=1,actual_start=4)
            log(6,"promote",mask=1)
            log(8,"release",again=True,receipt_end=7,cause="管理员召回")
            log(9,"requeue")
            self.assertEqual(reporting.run_history(db,"12_1")["requeues"],0)
            log(10,"requeue_ack",generation=1)
            log(11,"start","12_2",mask=4)
            log(12,"start",mask=2)
            result=reporting.run_history(db,"12_1")
            self.assertEqual(result["requeues"],1)
            self.assertEqual(cli.requeue_label(result)," · 重排 1 次")
            self.assertEqual(cli.requeue_label({"requeues":0}),"")
            self.assertEqual(result["runs"],[dict(number=1,start=4,end=7,mask=1,reason="管理员召回"),
                                             dict(number=2,start=12,end=None,mask=2,reason="运行中")])
