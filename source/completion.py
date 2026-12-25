"""Read-only argument suggestions for the public CLI."""
import argparse
import os
from pathlib import Path
import pwd
import re
import subprocess

from arguments import commands
from settings import SITE
from status_data import read_queue


def job_ids(action):
    if action == "recall" and os.geteuid() != 0:
        return
    uid = os.getuid()
    for job in read_queue()["jobs"]:
        key, state = job["key"], job["state"]
        if not re.fullmatch(r"[0-9]+(?:_[0-9]+)?", key):
            continue
        if action in ("show", "recall"):
            if action == "show" or state == "running":
                yield key
        elif job["uid"] == uid:
            if action == "cancel" or (action == "connect" and state == "running"):
                yield key
            elif action == "prefer" and job["tier"] in (2, 3) and job.get("reason") != "cancel":
                yield key
            elif action in ("hold", "resume") and state in ("pending", "restore"):
                if bool(job.get("user_hold")) == (action == "resume"):
                    yield key


def account_names(action):
    if os.geteuid() != 0 or SITE["control_ssh"]:
        return
    if action in ("enroll", "direct"):
        for user in pwd.getpwall():
            if user.pw_uid >= 1000 and user.pw_uid != 65534 and Path(user.pw_shell).name not in ("nologin", "false"):
                yield user.pw_name
        return
    # Admission is read only here. Calling an admin command would take the administration lock.
    from common import BASE
    for gate in (BASE / "admission").glob("user-*"):
        try:
            tier, elevated, opened = map(int, gate.read_text().split())
            user = pwd.getpwuid(int(gate.name[5:])).pw_name
        except (FileNotFoundError, KeyError, ValueError):
            continue
        if (action == "preview" or (action == "open" and not opened) or
                (action == "close" and opened) or (action == "grant" and tier != 1 and not elevated) or
                (action == "revoke" and elevated)):
            yield user


def values(action, arg, prefix):
    if arg.choices is not None:
        return map(str, arg.choices)
    if arg.dest == "job":
        return job_ids(action)
    if arg.dest == "user":
        return account_names(action)
    if arg.dest == "image" and not SITE["control_ssh"]:
        import containers
        try:
            out = containers.run("images", "--format", "{{.Repository}}:{{.Tag}} {{.ID}}", timeout=.8)
            return [item for item in out.stdout.split() if not item.startswith(("localhost/npu-job-pin:", "<"))
                    and re.fullmatch("[a-zA-Z0-9._:/-]+", item)]
        except (ValueError, OSError, subprocess.SubprocessError):
            return []
    if arg.dest == "node":
        node = read_queue().get("node") if SITE["snapshot_url"] else SITE["node"]
        return [node] if node else []
    if arg.dest == "npus":
        return map(str, range(1, SITE["devices"] + 1))
    if arg.dest in ("ids", "device_ids"):
        head, _, _ = prefix.rpartition(",")
        used = head.split(",") if "," in prefix else []
        ids = [str(n) for n in range(SITE["devices"])]
        if len(used) != len(set(used)) or any(n not in ids for n in used):
            return []
        return [",".join([*used, n]) for n in ids if n not in used]
    return []


def operands(parser, before, current):
    options = parser._option_string_actions
    positional = iter(arg for arg in parser._actions if not arg.option_strings)
    operand = next(positional, None)
    used = set()
    value = None
    end_options = False
    for word in before:
        if value is not None:
            value = None
            continue
        if not end_options and word == "--":
            end_options = True
            continue
        if not end_options and word.startswith("-"):
            name, sep, _ = word.partition("=")
            if name.startswith("-n") and not name.startswith("--") and len(name) > 2:
                name, sep = "-n", "="
            arg = options.get(name)
            if arg is None or arg.dest == "help":
                return []
            used.add(arg)
            if arg.nargs != 0 and not sep:
                value = arg
            continue
        if operand is None or operand.nargs == argparse.REMAINDER:
            return []
        operand = next(positional, None)
        if operand is not None and operand.nargs == argparse.REMAINDER:
            # argparse passes everything following connect's JobID to the command.
            return []

    action = parser.prog.split()[-1]
    if value is not None:
        return values(action, value, current)
    if not end_options:
        name, sep, prefix = current.partition("=")
        if name in options and sep and options[name].nargs != 0:
            return [name + "=" + item for item in values(action, options[name], prefix)
                    if item.startswith(prefix)]
        if "-n" in options and re.fullmatch(r"-n[0-9]+", current):
            return ["-n" + n for n in values(action, options["-n"], current[2:])]
        if current.startswith("-") or (not current and (operand is None or operand.nargs == argparse.REMAINDER)):
            for group in parser._mutually_exclusive_groups:
                if used.intersection(group._group_actions):
                    used.update(group._group_actions)
            flags = [name for name, arg in options.items() if arg not in used or arg.dest == "volume"]
            if operand is not None and operand.nargs == argparse.REMAINDER:
                flags.append("--")
            return flags
    if operand is not None and operand.nargs != argparse.REMAINDER:
        return values(action, operand, current)
    return []


def candidates(parser, words):
    if not words:
        return []
    before, current = words[:-1], words[-1]
    help_topic = before[:1] == ["help"]
    if help_topic:
        before = before[1:]
    children = commands(parser)
    if os.geteuid() != 0:
        children = {k:v for k,v in children.items() if k != "admin"}
    while children and before:
        parser = children.get(before[0])
        if parser is None:
            return []
        before = before[1:]
        children = commands(parser)
    if children:
        items = parser._option_string_actions if current.startswith("-") and not help_topic else children
    elif help_topic:
        return []
    else:
        items = operands(parser, before, current)
    return sorted({item for item in items if item.startswith(current)})
