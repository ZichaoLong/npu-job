"""Podman, SSH and static-page boundary tests. No engine or device needed."""
import argparse
import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import fixture
import cli
import containers as c
from web.pages import Pages, Fragment, trusted_text


class ImageJob(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.enter_patch = contextlib.ExitStack()
        self.addCleanup(self.enter_patch.close)
        for obj, name, value in ((c, "STATE", self.root / "state"), (c, "GRANTS", self.root / "grants"),
                                 (c, "config", lambda: dict(podman="/bin/podman")),
                                 (os, "getuid", lambda: 101)):
            self.enter_patch.enter_context(patch.object(obj, name, value))
        self.info = dict(Id="a"*64, Config={"Cmd": ["start"]})
        self.calls = []
        self.enter_patch.enter_context(patch.object(c, "run", self.run_engine))
        self.enter_patch.enter_context(contextlib.redirect_stderr(io.StringIO()))

    def run_engine(self, *args, **kw):
        self.calls.append(args)
        result = {"image": json.dumps([self.info]), "images": "sha256:" + self.info["Id"] + " false",
                  "create": "b"*64}.get(args[0], "")
        return subprocess.CompletedProcess(args, 0, stdout=result)

    def request(self, *options):
        args = cli.build_parser().parse_args(["submit", "--image", "demo:1", *options])
        return c.request(args, [])

    def test_submit_does_not_expose_metadata_or_pull(self):
        with patch.object(cli, "SITE", dict(cli.SITE, control_ssh=None)), \
                patch.object(sys, "argv", ["npu-job", "submit", "--image", "demo:1", "--", "private-argument"]), \
                patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0, "Submitted batch job 55")) as sbatch, \
                contextlib.redirect_stdout(io.StringIO()):
            cli.main()
        self.assertNotIn("private-argument", str(sbatch.call_args))
        self.assertFalse(any("pull" in a for a in self.calls))
        self.assertEqual(c.lookup("55")["image_id"], "a"*64)
        self.assertIsNone(c.lookup("99"))
        self.assertIn("tag", [a[0] for a in self.calls])
        with patch.object(os, "getuid", return_value=102):
            self.assertIsNone(c.lookup("55"))

    def test_private_context_read_only_and_distinct_restarts(self):
        token = self.request("-v", str(self.root) + ":/src:ro", "-w", "/src")
        with patch.object(c, "allocation", side_effect=[dict(job="9", attempt=i, generation=i-1, devices=[2, 7])
                                                     for i in (1, 2)]), patch.object(os, "execv") as start:
            c.launch(token)
            c.launch(token)
        creates = [row for row in self.calls if row[0] == "create"]
        self.assertEqual(start.call_count, 2)
        self.assertNotEqual(creates[0][3], creates[1][3])
        for argv in creates:
            self.assertIn("--rm", argv)
            self.assertIn("--pull=never", argv)
            self.assertIn("--http-proxy=false", argv)
            self.assertNotIn("--env", argv)
            self.assertEqual(argv[-1], "a"*64)
            self.assertIn("/dev/davinci7", argv)
            self.assertNotIn("/dev/davinci1", argv)
            self.assertIn(str(self.root) + ":/src:ro", argv)
            self.assertTrue(any(x.endswith(":/run/npu-job:ro") for x in argv))
        self.assertEqual(c.lookup("9")["attempt"], 2)

    def test_same_id_after_reset_is_independent(self):
        with patch.object(c,"current_epoch",return_value="initial"):
            token=self.request("--interactive","--keep")
            c.register(token,"1")
            self.assertTrue(c.lookup("1")["keep"])
        with patch.object(c,"current_epoch",return_value="b"*32):
            self.assertIsNone(c.lookup("1"))
            with self.assertRaisesRegex(ValueError,"归零"):
                c.register(token,"1")
            c.register(self.request(),"1")
            self.assertFalse(c.lookup("1")["keep"])
        with patch.object(c,"current_epoch",return_value="initial"):
            self.assertTrue(c.lookup("1")["keep"])

    def test_keep_and_arguments(self):
        with self.assertRaises(ValueError):
            self.request("--keep")
        for spec in (":/work", ".:rel", ".:/dev/device", ".:/run", ".:/home:Z", ".:/", ".:/a/../work"):
            with self.assertRaises(ValueError):
                c.volume(spec)
        token = self.request("--interactive", "--keep")
        with patch.object(c, "allocation", return_value=dict(job="9", attempt=1, generation=0, devices=[1])), \
                patch.object(os, "execv"), patch("interactive_session.report_prompt"):
            c.launch(token)
        self.assertNotIn("--rm", self.calls[-1])
        self.assertIn("--config", c.lookup("9")["save_command"])
        self.assertEqual(json.loads((c.directory(token) / "config.json").read_text()),
                         dict(self.info["Config"], WorkingDir="/"))

    def test_keep_does_not_inherit_the_debug_directory_or_command(self):
        self.info["Config"] = {"WorkingDir": "", "Cmd": [], "Entrypoint": None}
        args = cli.build_parser().parse_args(["submit", "--image", "demo:1", "--interactive",
                                              "--keep", "-w", "/project"])
        token = c.request(args, ["bash", "-ec", "private-argument"])
        config = json.loads((c.directory(token) / "config.json").read_text())
        self.assertEqual(config["WorkingDir"], "/")
        self.assertEqual(config["Cmd"], ["/bin/bash"])
        self.assertNotIn("private-argument", str(config))

    def test_keep_preserves_entrypoint_only_and_explicit_defaults(self):
        for config in (dict(Entrypoint=["python", "main.py"], WorkingDir="/app"),
                       dict(WorkingDir="/app", Cmd=["run"], Entrypoint=["env"], Env=["MODEL=v2"])):
            self.assertEqual(c.commit_config(config), config)
        self.assertEqual(c.commit_config({"Entrypoint": ["run"]}),
                         {"Entrypoint": ["run"], "WorkingDir": "/"})

    def test_never_remove_live_pid_or_unknown_container(self):
        token = self.request("--interactive", "--keep")
        root = c.directory(token)
        name = "npu-job-9-1-" + token[:10]
        item = dict(job="9", name=name, id="b"*64)
        c.save(root / "1", item)
        info = dict(Name=name, Id=item["id"], Image="a"*64, State=dict(Status="running", Pid=os.getpid()))
        with patch("unified.require_scope", return_value=self.root), patch.object(c, "container_info", return_value=info):
            count = len(self.calls)
            self.assertFalse(c.reconcile_attempt(root, dict(image_id="a"*64, keep=False), root / "1", "9"))
            info["Name"] = "different"
            with self.assertRaises(ValueError):
                c.reconcile_attempt(root, dict(image_id="a"*64, keep=False), root / "1", "9")
            self.assertEqual(len(self.calls), count)

    def test_attach_generation_is_checked(self):
        with patch.object(c, "allocation", return_value=dict(job="9", attempt=2)), \
                patch.object(c, "lookup", return_value=dict(job="9", attempt=1, id="a"*64)), \
                patch.object(os, "execv") as run:
            with self.assertRaises(ValueError):
                c.enter("9", False, ["cat"])
            run.assert_not_called()

    def test_gateway_terminal_modes(self):
        for args, mode in ((["31"], "-tt"), (["31", "--host","--", "cat"], "-T"),
                           (["--tty", "31", "--", "cat"], "-tt")):
            with patch.dict(cli.SITE, control_ssh="compute"), patch.object(sys, "argv", ["npu-job", "connect", *args]), \
                    patch("pwd.getpwuid", return_value=argparse.Namespace(pw_name="dev")), \
                    patch.object(os, "execvp", side_effect=SystemExit) as run, self.assertRaises(SystemExit):
                cli.main()
            self.assertEqual(run.call_args.args[1][1], mode)


class StaticPages(unittest.TestCase):
    def test_insertion_and_homepage_are_independent(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            (d/"index.html").write_text("<article><h2>Guide</h2><p>&lt;cmd&gt;</p></article>")
            for home in (True, False):
                (d/"a.json").write_text(json.dumps(dict(path="/help/", directory=tmp, title="Q&A", position=0, homepage=home)))
                pages = Pages(d, Path.read_text)
                self.assertEqual(bool(pages.home), home)
                page = pages.page("/help/")
                self.assertLess(page.index("Q&amp;A"), page.index("集群概览"))
                self.assertIn("&lt;cmd&gt;", page)

    def test_unsafe_fragment_is_rejected(self):
        for text in ['<script></script>', '<a href="//other/">x</a>', '<p onclick="evil">x</p>',
                     '<img src="bad">', '<a href="javascript:evil()">bad</a>', '<a>']:
            with self.assertRaises(ValueError):
                Fragment().render(text)

    def test_no_symlinks(self):
        with tempfile.TemporaryDirectory() as tmp:
            file = Path(tmp) / "file"
            file.write_text("test")
            link = file.with_name("link")
            link.symlink_to(file)
            with self.assertRaises(ValueError):
                trusted_text(link)
