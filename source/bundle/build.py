#!/usr/bin/env python3
"""Build a redistributable release from the maintained scheduler source."""
import argparse
import hashlib
import re
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

root=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(root))
from layout import VERSION, RPM_NAME, RPM_SHA
parser=argparse.ArgumentParser()
parser.add_argument("output",type=Path)
parser.add_argument("--artifacts",type=Path,help="directory with the pinned RPM and upstream tarball")
parser.add_argument("--manuals",type=Path,help="directory with admin.md, user.md and design.md")
args=parser.parse_args()
dist = args.artifacts or root.parent / "artifacts"
manuals = args.manuals or root.parent / "manuals"
# These inputs can be absent from an incomplete export even when all runnable
# Python files are present. A release must support native rebuilds and handover.
for directory, names in (
    (root, ("slurm-npu-job.spec", "controller.patch", "loopback.patch", "devices.patch", "task_npu_job.c", "site_grant.h")),
    (manuals, ("user.md", "npu-job-images.md", "admin.md", "design.md", "host.md", "multinode.md", "verification.md")),
):
    for filename in names:
        if not (directory / filename).is_file():
            raise SystemExit(f"required release input is missing: {directory / filename}")
out=args.output.resolve();out.mkdir(parents=True,exist_ok=True)
name="npu-job-site-"+VERSION
with tempfile.TemporaryDirectory() as tmp:
    release=Path(tmp)/name
    release.mkdir()
    for f in ("npu-job-site","layout.py","backend.py","direct.py","README.md"):
        shutil.copy2(root/"bundle"/f,release/f)
    shutil.copytree(root/"bundle/qualification",release/"qualification",ignore=shutil.ignore_patterns("__pycache__","*.pyc"))
    for folder in ("source","profiles","artifacts","manuals"):
        (release/folder).mkdir()
    for f in root.iterdir():
        if f.is_file():
            shutil.copy2(f,release/"source"/f.name)
    shutil.copytree(root.parent / "skills", release / "skills", ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    for folder in ("adapters","web","packaging","tests"):
        shutil.copytree(root/folder,release/"source"/folder,ignore=shutil.ignore_patterns("__pycache__","*.pyc"))
    for role in ("login","standalone"):
        shutil.copy2(root/"bundle"/("profile-"+role+".json"),release/"profiles"/(role+".json"))
    for f in ("slurm-25.11.9.tar.bz2", RPM_NAME + ".rpm"):
        shutil.copy2(dist / f, release / "artifacts" / f)
    if (manuals / "user.md.in").is_file():
        shutil.copy2(manuals / "user.md.in", release / "manuals" / "user.md.in")
        shutil.copy2(manuals / "images.md.in", release / "manuals" / "images.md.in")
    for document in manuals.glob("*.md"):
        shutil.copy2(document, release / "manuals" / document.name)
    shutil.copytree(root.parent / "host", release / "host")
    shutil.copytree(root.parent / "tools", release / "tools", ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    for document in (release/"manuals").glob("*.md"):
        for raw in re.findall(r'\]\((<[^>]+>|[^)]+)\)',document.read_text()):
            link=raw.strip("<>")
            if link.startswith(("https://","http://")):
                continue
            relative,_,anchor=link.partition("#")
            target=(document.parent/relative).resolve() if relative else document
            if release not in target.parents or not target.is_file():
                raise ValueError(f"{document.name}: missing relative link {link}")
            if anchor and not re.search(r"^#+ "+re.escape(anchor)+r"$",target.read_text(),re.M):
                raise ValueError(f"{document.name}: missing section {link}")
    def sha(p): return hashlib.sha256(p.read_bytes()).hexdigest()
    for artifact, expected in {
        "slurm-25.11.9.tar.bz2": "d238138c6c029045f3764b75f142171266992d07f47970e089fae386b1031cdb",
        RPM_NAME + ".rpm": RPM_SHA,
    }.items():
        if sha(release/"artifacts"/artifact)!=expected: raise ValueError("unrecognized native payload "+artifact)
    items=sorted(p for p in release.rglob("*") if p.is_file())
    (release/"SHA256SUMS").write_text("".join(f"{sha(p)}  {p.relative_to(release)}\n" for p in items))
    target=out/(name+".tar.gz")
    subprocess.run(["tar","--sort=name","--mode=u+rwX,go+rX,go-w","--mtime=@0","--owner=0","--group=0","--numeric-owner","-czf",target,"-C",tmp,name],check=True)
    (out/(target.name+".sha256")).write_text(f"{sha(target)}  {target.name}\n")
    print(target)
