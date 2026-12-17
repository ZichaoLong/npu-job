"""Regression cases for native records with multiline submissions and job arrays."""
import argparse
from contextlib import redirect_stderr
import io
import json
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

import fixture
import cli
from native_jobs import rows


def optional(value):
    return dict(set=value is not None, infinite=False, number=value or 0)


def record(job_id, **changes):
    native = dict(job_id=job_id, user_id=71, nodes="test-node", restart_cnt=2, qos="standard",
                  priority=optional(0), comment="as1,3,preempt,1,1,180,1,b,0,0",
                  submit_line="bash -c 'printf one\nprintf two'", job_state=["RUNNING"],
                  dependency="", state_reason="None", submit_time=optional(100),
                  start_time=optional(108), end_time=optional(None), array_job_id=optional(0),
                  array_task_id=optional(None), array_task_string="", array_max_tasks=optional(0))
    native.update(changes)
    return native


def response(*jobs):
    return json.dumps(dict(jobs=jobs, errors=[]), indent=2)


class NativeRecords(unittest.TestCase):
    def test_multiline_metadata_and_transition(self):
        job = record(74, job_state=["COMPLETED", "COMPLETING"], state_reason="Dependency",
                     dependency="afterok:70(unfulfilled)")
        table = rows(response(job, record(75, comment="")))
        self.assertEqual(list(table), ["74"])
        actual = table["74"]
        self.assertEqual((actual["JobId"], actual["UserId"], actual["JobState"]), (74, 71, "COMPLETING"))
        self.assertEqual((actual["Restarts"], actual["SubmitTime"], actual["EndTime"]), (2, 100, None))
        self.assertEqual((actual["Reason"], actual["Dependency"], actual["Priority"]),
                         ("Dependency", "afterok:70(unfulfilled)", 0))

    def test_array_keys_selected_nodes_and_throttle(self):
        grouped = record(80, array_job_id=optional(80), array_task_string="2-6:2,8%2",
                         array_max_tasks=optional(2), job_state=["PENDING"])
        split = record(81, array_job_id=optional(80), array_task_id=optional(0))
        data = response(split, grouped)
        table = rows(data)
        self.assertEqual(set(table), {"80_0", "80_2", "80_4", "80_6", "80_8"})
        self.assertTrue(all(j["ArrayTaskThrottle"] == 2 for j in table.values()))
        with patch.object(cli.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, data)), \
                patch.object(cli.subprocess, "check_output", return_value="test-node\n"), \
                patch.object(cli.os, "getuid", return_value=71), patch.object(cli.os, "execv") as launch:
            args = argparse.Namespace(job="80_0", node=None, command=[], tty=False, host=False)
            cli.enter_job(args, argparse.ArgumentParser())
            self.assertIn("--jobid=81", launch.call_args.args[1])
            for bad in ("80", "80_2", "80_17"):
                args.job = bad
                with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                    cli.enter_job(args, argparse.ArgumentParser())
            self.assertEqual(launch.call_count, 1)

    def test_empty_terminal_array_master_with_split_peer(self):
        master = record(80, array_job_id=optional(80), array_task_string="",
                        array_max_tasks=optional(1), job_state=["CANCELLED"])
        split = record(81, array_job_id=optional(80), array_task_id=optional(2))
        jobs = rows(response(master, split, record(90)))
        self.assertEqual(set(jobs), {"80_2", "90"})
        self.assertEqual(jobs["80_2"]["ArrayTaskThrottle"], 1)
        self.assertEqual(rows(response(master)), {})
        master["job_state"] = ["PENDING"]
        with self.assertRaises(ValueError):
            rows(response(master))

    def test_connect_checks_record_owner_and_state(self):
        for uid, state in ((72, ["RUNNING"]), (71, ["RUNNING", "COMPLETING"])):
            data = response(record(74, user_id=uid, job_state=state))
            with patch.object(cli.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, data)), \
                    patch.object(cli.os, "getuid", return_value=71), redirect_stderr(io.StringIO()), \
                    self.assertRaises(SystemExit):
                cli.enter_job(argparse.Namespace(job="74", node=None, command=[]), argparse.ArgumentParser())


if __name__ == "__main__":
    unittest.main(verbosity=2)
