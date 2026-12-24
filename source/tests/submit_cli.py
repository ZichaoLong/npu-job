"""Check allocation and terminal selection at the user CLI boundary."""
import contextlib
import errno
import io
import os
from pathlib import Path
import shlex
import sys
import unittest
from unittest.mock import patch

import fixture
import cli
import devices


class SubmitCLI(unittest.TestCase):
    def test_interactive_submissions_request_a_new_allocation(self):
        for prefix in (["submit", "--interactive"], ["submit", "--shell"], ["shell"]):
            with self.subTest(prefix=prefix):
                argv = ["npu-job", *prefix, "--device-ids", "1", "--time", "45m"]
                parent = {"SLURM_JOB_ID": "141", "SLURM_JOBID": "141", "SLURM_JOB_QOS": "primary-wait",
                          "SLURM_CONF": "/etc/slurm/slurm.conf", "TRAIN_CONFIG": "work.toml"}
                with patch.dict(cli.SITE, control_ssh=None, devices=4), patch.dict(os.environ, parent, clear=True), \
                        patch.object(sys, "argv", argv), patch.object(cli.interactive_session, "launch", side_effect=SystemExit) as run, \
                        contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                    cli.main()
                binary, options, command, env = run.call_args.args
                self.assertEqual(binary.name, "srun")
                self.assertIn("--gres=npu:id01:1", options)
                self.assertIn("--comment=as1:-:1,2700,i", options)
                self.assertIn("--qos=standard", options)
                self.assertEqual(command, [])
                self.assertFalse({"SLURM_JOB_ID", "SLURM_JOBID", "SLURM_JOB_QOS"} & env.keys())
                self.assertEqual((env["SLURM_CONF"], env["TRAIN_CONFIG"]), (parent["SLURM_CONF"], "work.toml"))

    def test_busy_devices_preserve_the_grant_but_do_not_infer_runtime_ids(self):
        for errors in ([OSError(errno.EBUSY, "busy"), PermissionError()], [OSError(errno.EIO, "I/O")]):
            output = io.StringIO()
            with patch.object(devices, "membership", return_value="/test/step_batch/user/task_0"), \
                    patch.object(devices, "task_job", return_value=71), \
                    patch.dict(devices.SITE, devices=2), \
                    patch.object(devices, "grant", return_value=dict(devices=[0, 1])), \
                    patch.object(os, "open", side_effect=errors), \
                    patch.object(devices, "show_runtime_ids") as runtime, contextlib.redirect_stdout(output):
                if errors[0].errno == errno.EIO:
                    with self.assertRaises(OSError):
                        devices.devices()
                else:
                    devices.devices()
                    self.assertIn("job host IDs 0,1", output.getvalue())
                    self.assertIn("busy Device 0", output.getvalue())
                    self.assertNotIn("step host IDs", output.getvalue())
                runtime.assert_not_called()

    def test_gateway_uses_the_parsed_job_type(self):
        for args, pty in ((["submit", "--interactive", "--npus", "1"], "-tt"),
                          (["submit", "--npus", "1", "--", "./train.sh", "--interactive"], "-T")):
            with self.subTest(args=args), patch.dict(cli.SITE, control_ssh="compute"), \
                    patch.object(sys, "argv", ["npu-job", *args]), \
                    patch.object(os, "execvp", side_effect=SystemExit) as run, self.assertRaises(SystemExit):
                cli.main()
            binary, command = run.call_args.args
            self.assertEqual((binary, command[1]), ("ssh", pty))
            self.assertTrue(command[-1].endswith(shlex.join(["/usr/local/bin/npu-job", *args])))


if __name__ == "__main__":
    unittest.main()
