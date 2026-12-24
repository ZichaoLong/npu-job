#!/usr/bin/env python3
"""Exercise offline installations, upgrades, fault recovery and removal.

Run with unpacked current and previous release directories. No live operations.
"""
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
from argparse import Namespace

sys.dont_write_bytecode = True
current, previous = (Path(arg).resolve(strict=True) for arg in sys.argv[1:])
site = runpy.run_path(str(current / "npu-job-site"))
import direct


def exercise(root, role):
    def run(release, *argv, fail=False):
        result = subprocess.run([sys.executable, "-B", release / "npu-job-site", "--root", root, *argv],
                                text=True, capture_output=True)
        if bool(result.returncode) != fail:
            raise RuntimeError(f"{argv}: {result.stdout} {result.stderr}")
        if not fail:
            return json.loads(result.stdout)

    config = root / "profile.json"
    baseline = "/etc/udev/rules.d/99-zz-lab.rules"
    rule = root / baseline[1:]
    rule.parent.mkdir(parents=True)
    data = json.loads((current / "profiles" / (role + ".json")).read_text())
    data["site"].update(owners=["first", "second"], direct_owners=["first", "second"])
    config.write_text(json.dumps(data))
    rule.write_bytes(direct.rule(data["site"]))
    for path in (rule, config):
        path.chmod(0o644)
    run(previous, "install", "--profile", config)
    run(current, "update-policy")
    run(current, "verify")
    assert (root / "usr/local/share/npu-job/VERSION").read_text().strip()==site["VERSION"]
    skill = root / "usr/local/share/npu-job/skills/npu-job"
    for item in ("SKILL.md", "public.json", "references/allocation.md"):
        assert (skill/item).read_bytes() == (current/"skills/npu-job"/item).read_bytes()
    if role=="standalone":
        template=(root/"etc/slurm/job_submit.lua").read_text()
        assert "qr[1]~=1" in template and "@INTERACTIVE_SECONDS@" not in template
    options = ["configure-direct", "--profile", "/profile.json", "--rule", baseline]
    revoke = [*options, "--revoke", "first"]
    if role == "standalone":
        assert run(current, *revoke, "--dry-run")["after"] == ["second"]
        run(current, *options, "--grant", "unknown", fail=True)
        original = rule.read_bytes()
        rule.write_bytes(original + b"# drift")
        run(current, *revoke, fail=True)
        rule.write_bytes(original)
        manager = site["Install"](root)
        args = Namespace(grant=None, revoke="first", inventory_file="/profile.json", rule=baseline,
                         dry_run=False, recover=False)
        for interrupt in (False, True):
            def fault(path, *params):
                if path == rule and path.read_bytes() == original:
                    if interrupt:
                        os._exit(47)
                    raise OSError("test failure")
                site["atomic"](path, *params)

            pid = os.fork()
            if pid == 0:
                try:
                    direct.configure(manager, site["read"](manager.manifest), args, fault,
                                     site["signature"], site["read"])
                except OSError as err:
                    if str(err) == "test failure":
                        os._exit(46)
                    raise
                os._exit(1)
            assert os.waitpid(pid, 0)[1] == (47 if interrupt else 46) << 8
            if interrupt:
                run(current, "verify", fail=True)
                run(current, "configure-direct", "--recover")
            assert json.loads(config.read_text()) == data and rule.read_bytes() == original
            run(current, "verify")
        assert run(current, *revoke)["changed"]
        assert not run(current, *revoke)["changed"]
        assert b"first" not in rule.read_bytes()
        run(current, *options, "--revoke", "second")
        assert b"u:second" not in rule.read_bytes()
        run(current,"verify")
        empty=json.loads((root / "etc/npu-job/site.json").read_text())
        assert empty["direct_owners"]==[] and empty["owners"]==["first","second"]
        run(current, *options, "--grant", "second")
        run(current, *options, "--grant", "first")
        assert rule.read_bytes() == original
        run(current, *revoke)
        run(current, "verify")
    else:
        run(current, *revoke, fail=True)
    run(current, "update-policy", "--revert")
    run(previous, "verify")
    if role == "standalone":
        assert json.loads((root / "etc/npu-job/site.json").read_text())["direct_owners"] == ["second"]
    run(previous, "remove")
    run(current, "install", "--profile", config)
    run(current, "verify")
    run(current, "remove")
    print(role, "passed")


for role in ("standalone", "login"):
    with tempfile.TemporaryDirectory() as work:
        exercise(Path(work), role)
