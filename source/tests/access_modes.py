"""Access transitions against numeric Linux ACLs, receipts and simulated timer data."""
from contextlib import ExitStack
from pathlib import Path
import stat
import struct
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import fixture
import access as a
import completion
from arguments import build_parser, commands


def opts(*args):
    return commands(build_parser())["admin"].parse_args(args)


class Modes(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.boot = root/"boot"
        self.boot.write_text("first\n")
        for field in ("MARK","STATE","BOOT","GATE"):
            stack.enter_context(patch.object(a, field, root/field.lower()))
        stack.enter_context(patch.dict(a.SITE, devices=2, direct_owners=[]))
        self.state = dict(schema=1, mode="scheduled", roster={}, applied={}, boot=None, require_shared=False)
        self.names = dict(alpha=2001, beta=2002)
        self.acls = {p:set() for p in a.device_paths(a.SITE)}
        def apply(site, allowed, target):
            for path, current in self.acls.items():
                self.assertIn(current, allowed)
                self.acls[path] = set(target.values())
        def store(value):
            self.state = value
        def read(path):
            self.assertEqual(path, a.STATE)
            return self.state
        stack.enter_context(patch.object(a,"read",side_effect=read))
        stack.enter_context(patch.object(a,"store",side_effect=store))
        stack.enter_context(patch.object(a,"identity",side_effect=self.names.__getitem__))
        stack.enter_context(patch.object(a,"job_gid",return_value=234))
        stack.enter_context(patch.object(a.grp,"getgrnam",return_value=SimpleNamespace(gr_gid=234)))
        stack.enter_context(patch.object(a,"acl_users",side_effect=lambda p,gid:self.acls[p]))
        self.replace = stack.enter_context(patch.object(a,"replace_acls",side_effect=apply))
        for name in ("idle","recheck","drained","sharing"):
            setattr(self,name,stack.enter_context(patch.object(a,name,return_value=[])))
        a.MARK.write_text("scheduled\n")

    def change(self, *args):
        return a.change(self.state,opts(*args))

    def switch(self, mode, *flags):
        token = self.change("access",mode,*flags,"--dry-run")["confirm"]
        return self.change("access",mode,*flags,"--confirm",token)

    def test_round_trip_and_uid_binding(self):
        self.assertTrue(a.scheduled())
        with self.assertRaises(ValueError):
            self.change("direct","grant","alpha")
        self.switch("direct")
        self.assertFalse(a.scheduled())
        self.change("direct","grant","alpha","--dry-run")
        self.assertFalse(self.state["roster"])
        self.change("direct","grant","alpha")
        self.assertFalse(self.change("direct","grant","alpha")["changed"])
        self.change("direct","grant","beta")
        self.change("direct","revoke","alpha")
        self.recheck.assert_called_with(a.SITE,{"alpha":2001})
        self.assertTrue(all(v == {2002} for v in self.acls.values()))
        self.switch("scheduled")
        self.assertTrue(a.scheduled())
        self.assertEqual(self.state["roster"],{"beta":2002})
        self.assertFalse(any(self.acls.values()))
        self.names["beta"] = 2200
        with self.assertRaisesRegex(ValueError,"UID changed"):
            self.switch("direct")
        self.change("direct","revoke","beta")
        self.assertTrue(a.scheduled())

    def test_missing_corrupt_or_unexpected_acl_blocks_dispatch(self):
        for text in ("", "scheduled ", "scheduled\ndirect\n", "direct\n"):
            a.MARK.write_text(text)
            self.assertFalse(a.scheduled())
        a.MARK.unlink()
        self.assertFalse(a.scheduled())
        a.MARK.write_text("scheduled\n")
        self.acls["/dev/davinci0"] = {9000}
        self.assertFalse(a.scheduled())
        with self.assertRaisesRegex(ValueError,"unknown device grants"):
            self.switch("direct")

    def test_never_grant_through_foreign_maintenance_or_changed_preview(self):
        token = self.change("access","direct","--dry-run")["confirm"]
        self.boot.write_text("second")
        with self.assertRaisesRegex(ValueError,"preview"):
            self.change("access","direct","--confirm",token)
        a.GATE.write_text("another operation")
        self.replace.assert_not_called()
        with patch.object(a,"read",side_effect=[self.state,dict(phase="installed",version=a.VERSION,
                         profile={"site":a.SITE}),a.SITE]):
            with self.assertRaisesRegex(ValueError,"maintenance"):
                a.execute(opts("access","direct","--dry-run"))
        self.assertEqual(a.GATE.read_text(),"another operation")

    def test_busy_or_unverified_data_refuses_without_mutation(self):
        self.drained.side_effect = ValueError("native jobs remain")
        with self.assertRaisesRegex(ValueError,"jobs"):
            self.switch("direct")
        self.drained.side_effect = None
        self.sharing.return_value = [1]
        with self.assertRaisesRegex(ValueError,"driver sharing"):
            self.switch("direct","--require-shared")
        self.sharing.return_value = []
        self.switch("direct","--require-shared")
        self.change("direct","grant","alpha")
        self.idle.side_effect = ValueError("handle")
        with self.assertRaisesRegex(ValueError,"handle"):
            self.change("direct","revoke","alpha")
        self.assertTrue(all(v == {2001} for v in self.acls.values()))
        self.sharing.return_value = [0]
        with self.assertRaisesRegex(ValueError,"driver sharing"):
            self.change("direct","grant","beta")

    def test_interrupt_and_only_withdraw_on_recovery(self):
        self.switch("direct")
        self.change("direct","grant","alpha")
        apply = self.replace.side_effect
        def interrupt(*args):
            self.acls["/dev/davinci0"] = {2001,2002}
            raise OSError("power failure")
        self.replace.side_effect = interrupt
        with self.assertRaises(OSError):
            self.change("direct","grant","beta")
        self.assertFalse(a.scheduled())
        with self.assertRaisesRegex(ValueError,"recover"):
            self.switch("scheduled")
        # A second interruption must not forget a partially added UID.
        with self.assertRaises(OSError):
            self.switch("recover")
        self.assertIn("beta", self.state["pending"]["applied"])
        self.replace.side_effect = apply
        self.switch("recover")
        self.assertFalse(any(self.acls.values()))
        self.assertEqual(self.state["roster"],{"alpha":2001})
        self.assertFalse(a.scheduled())
        self.switch("direct")
        self.recheck.side_effect = ValueError("stale")
        with self.assertRaisesRegex(ValueError,"stale"):
            self.change("direct","revoke","alpha")
        self.assertFalse(any(self.acls.values()))
        self.recheck.side_effect = None
        self.switch("recover")
        self.assertFalse(self.state["roster"])

    def test_reboot_udev_and_reconfirmation(self):
        self.switch("direct")
        self.change("direct","grant","alpha")
        self.boot.write_text("next")
        self.acls = {p:set() for p in self.acls}
        self.assertFalse(a.report(self.state)["healthy"])
        self.assertEqual(a.own_access(2001),"unknown")
        with self.assertRaises(ValueError):
            self.change("direct","grant","beta")
        self.switch("direct")
        with patch.object(a.pwd,"getpwuid",return_value=SimpleNamespace(pw_name="alpha")):
            self.assertEqual(a.own_access(2001),"allowed")
            self.assertEqual(a.own_access(2002),"denied")
        self.acls["/dev/davinci1"] = set()
        self.assertFalse(a.report(self.state)["healthy"])
        self.switch("direct")
        self.assertTrue(a.report(self.state)["healthy"])

    def test_completion_and_no_secondary_command(self):
        for uid, visible in ((0, True), (1000, False)):
            with patch.object(a.os,"geteuid",return_value=uid):
                for args in (["ad"],["help","ad"],["admin","acc"],["help","admin","dir"]):
                    self.assertEqual(bool(completion.candidates(build_parser(),args)),visible)


class ACL(unittest.TestCase):
    def test_posix_layout(self):
        none = 2**32-1
        data = [(1,6,none),(2,6,2001),(4,0,none),(8,6,222),(16,6,none),(32,0,none)]
        def encode(entries):
            return b"\x02\0\0\0" + b"".join(struct.pack("<HHI", *e) for e in entries)
        with patch.object(a.os, "lstat", return_value=SimpleNamespace(st_mode=stat.S_IFCHR,st_uid=0)), \
                patch.object(a.os,"getxattr",return_value=encode(data)) as xattr:
            self.assertEqual(a.acl_users("node",222),{2001})
            for raw in (encode(data[:-1]),encode(data+[(8,6,250)]),encode(data[:1]+[(2,4,900)]+data[2:]),
                        b"x",encode(data[:-1]+[(32,6,none)])):
                xattr.return_value = raw
                with self.assertRaises(ValueError):
                    a.acl_users("node",222)

    def test_unknown_stale_busy_or_missing_hardware(self):
        row = dict(id=0,users={},unknown=0,processes=0)
        data = dict(devices=[row],available=True,last={"smi":100})
        with patch.object(a,"read",return_value=data), patch.object(a.time,"time",return_value=101):
            for diagnosis in (dict(available=False),dict(last={"smi":33}),dict(devices=[]),
                              dict(devices=[dict(row,unknown=1)]),
                              dict(devices=[dict(row,processes=1,users={"a":[1,12]})])):
                with patch.dict(data,diagnosis), self.assertRaises(ValueError):
                    a.idle({"devices":1})


class ColdSnapshot(unittest.TestCase):
    def test_external_gate_kept_on_success_and_failure(self):
        import admin
        with tempfile.TemporaryDirectory() as work, ExitStack() as stack:
            root = Path(work)
            (root/"admission").mkdir()
            (root/"node/active").mkdir(parents=True)
            gate=root/"admission/maintenance"
            gate.write_text("external maintenance\n")
            import reset
            (root/"admission/tickets").mkdir()
            (root/"queue.json").write_text(admin.json.dumps(dict(jobs=[],frozen=True,at=admin.time.time(),epoch="test")))
            stack.enter_context(patch.object(admin,"current_epoch",return_value="test"))
            stack.enter_context(patch.object(reset,"schema"))
            for field in ("BASE", "RUN", "PRIVATE"):
                stack.enter_context(patch.object(admin,field,root))
            stack.enter_context(patch.object(a,"match_gate",side_effect=lambda p:gate.read_text()))
            stack.enter_context(patch.object(a,"drained"))
            cmd=stack.enter_context(patch.object(admin,"cmd",side_effect=lambda name,*a:"DBD Agent queue size: 0" if name=="sdiag" else ""))
            stack.enter_context(patch.object(admin,"native_controller_active",return_value=False))
            backup=stack.enter_context(patch.object(admin,"backup",return_value="ok"))
            self.assertEqual(admin.cold_backup("folder","saved"),"ok")
            with patch.object(admin,"cmd",side_effect=lambda n,*a:"DBD Agent queue size: 1" if n=="sdiag" else ""):
                with self.assertRaisesRegex(ValueError,"pending accounting"):
                    admin.cold_backup("folder","saved")
            backup.assert_called_once_with("folder",cold=True,portable=False)
            with self.assertRaises(ValueError):
                admin.cold_backup("folder")
            backup.side_effect=OSError("snapshot interrupted")
            with self.assertRaises(OSError):
                admin.cold_backup("folder","saved")
            self.assertEqual(gate.read_text(),"external maintenance\n")
            backup.side_effect=lambda *args,**kwargs:gate.write_text("another operation\n")
            with self.assertRaisesRegex(ValueError,"changed"):
                admin.cold_backup("folder","saved")
            self.assertEqual(gate.read_text(),"another operation\n")
