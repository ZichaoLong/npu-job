"""No device file or runtime is required for these diagnostics and lease tests."""
from contextlib import redirect_stdout, ExitStack
import errno
import io
import json
import os
import runpy
import subprocess
import sys
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch, Mock

import fixture
import admin
import allocation
from adapters import cann
import devices
import node
from policy import Job, Policy, ALL


def entity(i, detail="shared dev used by ns id:"):
    return (f"udevid {i} type(davinci entity near real) status 'ready, sia' added_udevid {i} chip_type cloud_v2\n"
            f" remote udevid {i}\n has os device\n {detail}\n")


class DriverState(unittest.TestCase):
    def test_namespace_and_sharing_are_separate_from_activity(self):
        rows=cann.parse_uda(entity(0)+entity(1,"shared dev used by ns id: 0 3 127")+
                            entity(2,"has used by container, ns id 0")+entity(3,""),5)
        self.assertEqual(rows[0],dict(state="shared",namespaces=[]))
        self.assertEqual(rows[1],dict(state="shared",namespaces=[0,3,127]))
        self.assertEqual(rows[2]["state"],"exclusive_in_use")
        for i in (3,4):
            self.assertEqual(rows[i]["state"],"unknown")

    def test_unrecognized_uda_fails_closed_only_when_enabled(self):
        for text in ("", "unknown", entity(0)*2, entity(0).replace("ready","fault"),
                     entity(0).replace("added_udevid 0","added_udevid 1"),
                     entity(0,"shared dev used by ns id: n/a")):
            self.assertEqual(cann.parse_uda(text,1)[0]["state"],"unknown")
        with patch.object(node,"uda_devices",return_value=cann.parse_uda(entity(1),2)) as read:
            self.assertEqual(node.sharing_blocks({}),{})
            read.assert_not_called()
            self.assertEqual(node.sharing_blocks({"require_shared":True}),{0:"unknown"})
            p=Policy()
            p.offline=ALL ^ 2
            a,b=Job("1",51,1,1,0,fixed=1),Job("2",52,1,1,0,fixed=2)
            p.submit(a)
            p.submit(b)
            self.assertEqual(p.decide()[1:3],(b,2))

    def test_admin_passive_report_does_not_infer_idle_or_availability(self):
        q=dict(epoch="initial",frozen=False,at=10,offline=[1],jobs=[dict(key="8",mask=1)])
        snap=dict(hardware_stale=True,queue=q,queue_stale=False,hardware={"at":1,"devices":[dict(id=1,core=0)]})
        with patch("status_data.read_status",return_value=snap), patch.object(node,"active",return_value=[]), \
             patch.object(node,"uda_devices",return_value=cann.parse_uda(entity(0),2)), \
             patch("subprocess.run",side_effect=AssertionError), patch("os.open",side_effect=AssertionError):
            data=admin.device_health(dict(require_shared=True))
        self.assertFalse(data["probed"])
        first,second=data["devices"]
        self.assertEqual(first["jobs"],["8"])
        self.assertIsNone(second["sample"])
        self.assertIsNone(second["usable"])
        self.assertTrue(second["sharing_blocked"])

    def test_step_metadata_cannot_broaden_grant(self):
        item=dict(tres=dict(allocation="gres/npu=1",per=dict(node="gres/npu:id09:1")))
        self.assertIsNone(allocation.step_devices(item,[4]))
        self.assertEqual(allocation.step_devices(item,[4,9]),[9])

    def probe(self, errors, step, mapping=None, fail=None):
        out=io.StringIO()
        with patch.object(devices,"membership",return_value="/test"), \
             patch.object(devices,"task_job",return_value=9), \
             patch.object(devices,"step_info",return_value=dict(host_devices=step)), \
             patch.object(devices,"grant",return_value=dict(job="9",devices=[0,1,2,3],generation=1,attempt=2)), \
             patch.object(os,"open",side_effect=errors) as opened, patch.object(os,"close") as closed, \
             patch.object(devices,"runtime_ids",return_value=mapping,side_effect=fail) as runtime, redirect_stdout(out):
            devices.devices(machine=True)
        self.assertEqual([x.args[0] for x in opened.call_args_list],
                         [f"/dev/davinci{i}" for i in (step if step is not None else range(4))])
        self.assertEqual(closed.call_count,len([x for x in errors if type(x)==int]))
        return json.loads(out.getvalue()),runtime

    def test_probes_separate_busy_denied_io_and_allocation(self):
        data,call=self.probe([OSError(errno.EBUSY,"busy"),PermissionError(),OSError(errno.EIO,"io"),11],None)
        self.assertEqual(data["devices"],[0,1,2,3])
        self.assertEqual((data["busy"],data["denied"],data["opened"]),([0],[1],[3]))
        self.assertEqual(data["errors"],[dict(host_id=2,errno=errno.EIO)])
        self.assertEqual(data["mapping_state"],"busy")
        self.assertIsNone(data["device_map"])
        call.assert_not_called()
        data,call=self.probe([PermissionError()],[2])
        self.assertEqual(data["denied"],[2])
        call.assert_not_called()

    def test_runtime_failure_and_partial_visibility(self):
        data,_=self.probe([11],[2],fail=RuntimeError("aclInit: 507899"))
        self.assertEqual((data["mapping_state"],data["reason"]),("failed","aclInit: 507899"))
        for ids in ([2],[1,2]):
            data,_=self.probe([12]*len(ids),ids,[dict(host_id=2,logical_id=0)])
            self.assertEqual(data["mapping_complete"],len(ids)==1)
            self.assertEqual(data["mapping_state"],"verified")
            self.assertEqual(data["probed_devices"],ids)

    def test_runtime_refuses_empty_duplicate_or_foreign_mappings(self):
        for physical in ([],[1,1],[9],[2,1]):
            acl=Mock()
            acl.aclInit.return_value=0
            def count(pointer):
                pointer._obj.value=len(physical)
                return 0
            def lookup(i,pointer):
                pointer._obj.value=physical[i]
                return 0
            acl.aclrtGetDeviceCount.side_effect=count
            acl.aclrtGetPhyDevIdByUserDevId.side_effect=lookup
            with patch.object(cann.ctypes,"CDLL",return_value=acl):
                if physical==[2,1]:
                    self.assertEqual(cann.runtime_ids([1,2],devices.SITE)[0]["host_id"],2)
                else:
                    with self.assertRaises(RuntimeError):
                        cann.runtime_ids([1,2],devices.SITE)
            acl.aclFinalize.assert_called_once()


class Qualification(unittest.TestCase):
    def setUp(self):
        root=Path(__file__).resolve().parents[1]
        folder=root/"bundle/qualification" if (root/"bundle").is_dir() else root.parent/"qualification"
        self.path=folder/"device-boundary.py"
        self.probe=runpy.run_path(str(self.path))

    def test_maintenance_check_cannot_be_implicit(self):
        grant=dict(allocation=dict(id="id",host_devices=[1],generation=0,attempt=1),
                   step=dict(id="batch",host_devices=[1]))
        for check in ("grant","nodes","cann","torch"):
            out=io.StringIO()
            with patch.object(sys,"argv",[str(self.path),"--expect","1","--check",check]), \
                 patch.object(os,"geteuid",return_value=71), patch.object(os,"open",side_effect=AssertionError), \
                 patch.object(subprocess,"check_output",return_value=json.dumps(grant)), \
                 patch.object(cann.ctypes,"CDLL",side_effect=AssertionError),redirect_stdout(out):
                self.assertEqual(self.probe["main"](),int(check!="grant"))
            self.assertEqual(json.loads(out.getvalue())["ok"],check=="grant")

    def test_only_real_denial_or_missing_container_node_counts(self):
        check=self.probe["check_nodes"]
        for exc in (PermissionError(errno.EACCES,"denied"),OSError(errno.EBUSY,"busy"),
                    FileNotFoundError(errno.ENOENT,"missing"),99):
            for container in (False,True):
                with patch.object(os,"open",side_effect=[71,exc]), patch.object(os,"close"):
                    if isinstance(exc,PermissionError) or container and isinstance(exc,FileNotFoundError):
                        self.assertEqual(check([1],[0],container)[1],"opened")
                    else:
                        with self.assertRaises((OSError,RuntimeError)):
                            check([1],[0],container)


class Release(unittest.TestCase):
    def setUp(self):
        stack=ExitStack()
        self.addCleanup(stack.close)
        self.root=Path(stack.enter_context(tempfile.TemporaryDirectory()))
        for folder in ("active","released","plans","grants","stops","private"):
            (self.root/folder).mkdir()
        for attr in ("BASE","NODE"):
            stack.enter_context(patch.object(node,attr,self.root))
        stack.enter_context(patch.object(node,"current_epoch",return_value="initial"))
        stack.enter_context(patch.object(node.access,"scheduled",return_value=True))
        stack.enter_context(patch.dict(node.SITE,devices=2,direct_owners=[]))
        self.record=dict(job=3,gen=0,mask=1,attempt=1,uid=51,sluid="first")
        node.write(self.root/"active/3-0",self.record)

    def test_live_check_is_per_device_and_repeated_in_prolog(self):
        hb=self.root/"heartbeat"
        hb.touch()
        node.write(self.root/"private/control.json",dict(require_shared=True))
        with patch.object(node,"HEARTBEAT",hb), patch.object(node,"uda_devices",
              return_value=cann.parse_uda(entity(1),2)):
            for mask,reason in ((1,"previous Device release"),(2,None)):
                node.plan(4,0,52,mask,180,1)
                (self.root/"grants/4").write_text(f"52 0 {mask} 9999999999 1")
                if reason:
                    with self.assertRaisesRegex(RuntimeError,reason):
                        node.local_start(4,0,52,20,"second")
                else:
                    node.local_start(4,0,52,20,"second")
            with self.assertRaisesRegex(RuntimeError,"unconfirmed"):
                node.check_sharing(1)
            self.assertEqual(len(node.active()),2)

    def test_interrupted_release_commit_requires_exact_matching_receipt(self):
        path=self.root/"released/3-0"
        for changed in (dict(attempt=2),dict(mask=2),dict(uid=52),dict(sluid="later")):
            node.write(path,dict(self.record,**changed,end=200))
            with self.assertRaises(RuntimeError), patch.object(node,"release_blocker",return_value=None):
                node.finish(3,51,0,"first")
            self.assertEqual(node.active(),[self.record])
        node.write(path,dict(self.record,end=200))
        with patch.object(node,"release_blocker",side_effect=AssertionError):
            node.finish(3,51,0,"first")
        self.assertEqual(node.active(),[])

    def test_wrong_sluid_and_release_retry(self):
        with self.assertRaises(RuntimeError):
            node.finish(3,51,0,"later")
        with patch.object(node,"user_tasks",return_value=False), \
             patch.object(node,"driver_clear",side_effect=ValueError("incomplete")), \
             patch.object(time,"monotonic",side_effect=[0,1,71]), patch.object(time,"sleep"):
            with self.assertRaisesRegex(RuntimeError,"driver_unverified"):
                node.finish(3,51,0,"first")
        self.assertEqual(node.release_status(3,0),"driver_unverified")
        self.assertEqual(node.active(),[self.record])
        with patch.object(node,"user_tasks",return_value=False), patch.object(node,"driver_clear",return_value=True):
            node.finish(3,51,0,"first")
            node.finish(3,51,0,"first")
        self.assertIsNone(node.release_status(3,0))
        self.assertEqual(node.active(),[])
        self.assertTrue((self.root/"released/3-0").exists())

    def test_task_appears_during_driver_query_and_independent_driver_owners(self):
        with patch.object(node,"driver_clear",return_value=True), patch.object(node,"user_tasks",side_effect=[False,True]):
            self.assertEqual(node.release_blocker(self.record),"tasks_remaining")
        with patch.object(node,"task_pids",side_effect=PermissionError()):
            self.assertEqual(node.release_blocker(self.record),"cgroup_unverified")
        with patch.object(node,"user_tasks",return_value=False), patch.object(node.subprocess,"check_output",return_value=""), \
             patch.object(node,"parse_devices",return_value=({0:{},1:{}},[(os.getpid(),1)])) as parser:
            self.assertIsNone(node.release_blocker(self.record))
            parser.return_value=({0:{},1:{}},[(os.getpid(),0)])
            self.assertEqual(node.release_blocker(self.record),"driver_process")
