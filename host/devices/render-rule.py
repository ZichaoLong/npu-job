#!/usr/bin/env python3
"""Emit the CANN device ACL baseline for the site's explicit direct-access list."""
import argparse
import json
from pathlib import Path
import re
import sys


def render(site):
    owners = site["direct_owners"]
    if (not isinstance(owners, list) or not set(owners) <= set(site["owners"])
            or any(not re.fullmatch(r"[a-z_][a-z0-9_-]{0,30}", user) for user in owners)):
        raise ValueError("invalid direct_owners")
    acl = ["u::rw-"] + [f"u:{user}:rw-" for user in sorted(set(owners))] + ["g::---"]
    if owners:
        acl.append("m::rw-")
    acl.append("o::---")
    return ("""ACTION!="add|change", GOTO="npu_job_site_end"
SUBSYSTEM=="devdrv-class", KERNEL=="davinci[0-9]*", GOTO="npu_job_site_apply"
KERNEL=="davinci_manager|devmm_svm|hisi_hdc", GOTO="npu_job_site_apply"
GOTO="npu_job_site_end"
LABEL="npu_job_site_apply"\n""" +
       'OWNER:="HwHiAiUser", GROUP:="HwHiAiUser", MODE:="0600", '
       'RUN+="/usr/bin/setfacl --set ' + ",".join(acl) + ' $devnode"\nLABEL="npu_job_site_end"\n').encode()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("profile", type=Path)
    args = parser.parse_args()
    site = json.loads(args.profile.read_text())["site"]
    sys.stdout.buffer.write(render(site))
