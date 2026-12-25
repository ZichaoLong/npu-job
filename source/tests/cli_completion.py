"""Exercise the same argparse and Bash entry points used by an interactive shell."""
import contextlib
import io
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace
from unittest.mock import patch

SOURCE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SOURCE))
import cli
import completion
from arguments import build_parser, commands


def queue_rows():
    uid = os.getuid()
    cases = (("101", uid, "running", 3, False), ("102_4", uid, "pending", 2, False),
             ("103", uid, "restore", 3, True), ("104", uid, "running", 1, False),
             ("201", uid + 1, "running", 3, False), ("202", uid + 1, "pending", 3, False))
    return [dict(key=k, uid=u, state=s, tier=t, user_hold=h) for k, u, s, t, h in cases]


class CommandHelp(unittest.TestCase):
    def invoke(self, argv):
        output = io.StringIO()
        with patch.object(sys, "argv", ["npu-job", *argv]), \
                contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            try:
                cli.main()
            except SystemExit as exc:
                return exc.code, output.getvalue()
        return 0, output.getvalue()

    def test_every_leaf_has_readable_help(self):
        root = build_parser()
        with patch.object(os, "geteuid", return_value=1001), patch.object(os, "execv") as execute:
            for name, child in commands(root).items():
                topics = [[name, a] for a in commands(child)] or [[name]]
                for topic in topics:
                    with self.subTest(topic=topic):
                        direct = self.invoke([*topic, "--help"])
                        self.assertEqual(self.invoke(["help", *topic]), direct)
                        self.assertEqual(direct[0], 0)
                        self.assertIn("npu-job " + " ".join(topic), direct[1])
            self.assertEqual(self.invoke([]), self.invoke(["--help"]))
            self.assertEqual(self.invoke(["admin"]), self.invoke(["admin", "--help"]))
            self.assertIn("新登记的账户默认关闭提交", self.invoke(["help", "admin", "enroll"])[1])
            self.assertIn("primary-preempt", self.invoke(["admin", "enroll", "-h"])[1])
            code, output = self.invoke(["admin", "open", "USER"])
            self.assertEqual(code, 2)
            self.assertIn("root", output)
            self.assertEqual(self.invoke(["help", "submit", "unknown"])[0], 2)
            execute.assert_not_called()


class Completion(unittest.TestCase):
    def setUp(self):
        self.parser = build_parser()

    def complete(self, *words):
        return completion.candidates(self.parser, list(words))

    def test_id_visibility_and_order_of_options(self):
        with patch.object(completion, "read_queue", return_value={"jobs": queue_rows()}):
            expected = {"show": ["101", "102_4", "103", "104", "201", "202"],
                        "connect": ["101", "104"], "cancel": ["101", "102_4", "103", "104"],
                        "prefer": ["101", "102_4", "103"], "hold": ["102_4"], "resume": ["103"]}
            for name, result in expected.items():
                with self.subTest(name=name):
                    self.assertEqual(self.complete(name, ""), result)
            self.assertEqual(self.complete("show", "--json", "102_"), ["102_4"])
            self.assertEqual(self.complete("show", "101", "--j"), ["--json"])
            self.assertEqual(self.complete("show", "--", "201"), ["201"])
            self.assertEqual(self.complete("connect", "--node", "node", ""), ["101", "104"])
            self.assertFalse(self.complete("cancel", "101", "10"))
            with patch.object(os, "geteuid", return_value=0):
                self.assertEqual(self.complete("admin", "recall", ""), ["101", "104", "201"])
            with patch.object(os, "geteuid", return_value=1001):
                self.assertFalse(self.complete("admin", "recall", ""))

    def test_typed_values_and_free_text(self):
        with patch.dict(completion.SITE, devices=3), patch.object(os, "geteuid", return_value=0):
            for words, expected in (
                (["help", "admin", "en"], ["enroll"]), (["admin", "enroll", "--tier", ""], ["1", "2", "3"]),
                (["submit", "--qos", "p"], ["primary-preempt", "primary-wait", "priority"]),
                (["submit", "--qos=pri"], ["--qos=primary-preempt", "--qos=primary-wait", "--qos=priority"]),
                (["submit", "-n", ""], ["1", "2", "3"]), (["submit", "-n2"], ["-n2"]),
                (["submit", "--device-ids", "1,"], ["1,0", "1,2"]),
                (["admin", "drain", "0,0,"], []), (["submit", "-n", "2", "--dev"], []),
                (["submit", "--", ""], []), (["submit", "--", "python", "--q"], []),
                (["submit", "python", "--time", ""], []), (["connect", "101", "--", ""], []),
                (["admin", "restore", ""], []), (["status", "--json", "--j"], []),
            ):
                with self.subTest(words=words):
                    self.assertEqual(self.complete(*words), expected)

    def test_login_node_uses_compute_snapshot(self):
        with patch.dict(completion.SITE, node="login", snapshot_url="http://upstream"), \
                patch.object(completion, "read_queue", return_value={"node": "compute", "jobs": []}):
            self.assertEqual(self.complete("connect", "--node", ""), ["compute"])

    def test_account_actions_use_enrollment_and_open_state(self):
        import common
        with tempfile.TemporaryDirectory() as tmp, patch.object(common, "BASE", Path(tmp)), \
                patch.dict(completion.SITE, control_ssh=None), patch.object(os, "geteuid", return_value=0):
            gates = Path(tmp) / "admission"
            gates.mkdir()
            for uid, record in ((1001, "3 0 0"), (1002, "2 1 1"), (1003, "1 0 1")):
                (gates / f"user-{uid}").write_text(record)
            with patch.object(completion.pwd, "getpwuid", side_effect=lambda uid: SimpleNamespace(pw_name=f"user{uid}")):
                self.assertEqual(self.complete("admin", "open", ""), ["user1001"])
                self.assertEqual(self.complete("admin", "close", ""), ["user1002", "user1003"])
                self.assertEqual(self.complete("admin", "grant", ""), ["user1001"])
                self.assertEqual(self.complete("admin", "revoke", ""), ["user1002"])

    def test_bash_reads_public_queue_without_filename_fallback(self):
        jobs = queue_rows()
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200 if self.path == "/api/queue" else 404)
                self.end_headers()
                self.wfile.write(json.dumps({"jobs": jobs}).encode())

            def log_message(self, *args):
                pass

        with tempfile.TemporaryDirectory() as tmp, HTTPServer(("127.0.0.1", 0), Handler) as server:
            folder = Path(tmp)
            (folder / "123-unrelated-file").touch()
            (folder / "123-unrelated-directory").mkdir()
            stub = folder / "npu-job"
            stub.write_text("#!/bin/sh\nexec " + shlex.join([sys.executable, "-EsB", str(SOURCE / "cli.py")]) + ' "$@"\n')
            stub.chmod(0o755)
            config = folder / "profile.json"
            config.write_text(json.dumps(dict(devices=4, snapshot_url=f"http://127.0.0.1:{server.server_port}")))
            env = dict(os.environ, PATH=tmp + os.pathsep + os.environ["PATH"], NPU_JOB_CLIENT_CONFIG=str(config))
            def bash(*words):
                script = r'''
source "$1"
shift
COMP_WORDS=(npu-job "$@")
COMP_CWORD=$((${#COMP_WORDS[@]}-1))
COMP_LINE="${COMP_WORDS[*]}"
COMP_POINT=${#COMP_LINE}
_npu_job_complete
complete -p npu-job
for candidate in "${COMPREPLY[@]}"; do printf '%s\n' "$candidate"; done
'''
                out = subprocess.check_output(["bash", "--noprofile", "--norc", "-c", script, "bash",
                                               SOURCE / "packaging/npu-job-completion", *words],
                                              cwd=folder, env=env, text=True)
                spec, *matches = out.splitlines()
                self.assertEqual(spec, "complete -F _npu_job_complete npu-job")
                return matches
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            try:
                self.assertEqual(bash("hold", "102_"), ["102_4"])
                self.assertEqual(bash("show", "--json", "20"), ["201", "202"])
                self.assertEqual(bash("submit", "--qos", "=", "sta"), ["standard"])
                self.assertEqual(bash("submit", "--", "123"), [])
                jobs.clear()
                self.assertEqual(bash("show", ""), [])
            finally:
                server.shutdown()
                thread.join()
            server.server_close()
            self.assertEqual(bash("connect", "123"), [])


if __name__ == "__main__":
    unittest.main()
