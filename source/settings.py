"""Public site topology. Only administrator-installed files supply daemon settings."""
import ipaddress
import json
from pathlib import Path
import re
import socket

# The native Slurm grant ABI carries an unsigned 32-bit device mask.
MAX_DEVICES = 32
CONFIG = Path("/etc/npu-job/site.json")


# Empty inventory lets build tools and CLI help run before a deployment exists.
# Every installed or explicitly selected profile must declare its inventory.
def defaults():
    return dict(cluster="npu", node=socket.gethostname().split(".")[0], devices=0,
                owners=[], direct_owners=[], resource_pool="host", backend="cann",
                runtime_library="libacl_rt.so", client_bin="/opt/npu-job-slurm/25.11.9/bin",
                control_ssh=None, ssh_alias=None, snapshot_url=None, web_bind="127.0.0.1",
                web_port=8788, npu_smi="/usr/local/bin/npu-smi")


def read_site(path=CONFIG):
    return validate_site(json.loads(path.read_text()))


def validate_site(profile):
    base = defaults()
    unknown = profile.keys() - base.keys()
    if unknown:
        raise ValueError(f"Unknown settings: {sorted(unknown)}")
    s = dict(base, **profile)
    if not re.fullmatch(r"[a-z][a-z0-9_]{0,40}",s["cluster"]) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,126}",s["node"]):
        raise ValueError("Invalid cluster or node name")
    if type(s["devices"]) is not int or not 1<=s["devices"]<=MAX_DEVICES:
        raise ValueError(f"Device count must be between 1 and {MAX_DEVICES} (native grant format)")
    if s["backend"] != "cann":
        raise ValueError("Unsupported device backend. Available backend: cann")
    if not isinstance(s["runtime_library"], str) or not (Path(s["runtime_library"]).is_absolute() or re.fullmatch(r"[a-zA-Z0-9_-]+\.so(?:\.[0-9]+)*", s["runtime_library"])):
        raise ValueError("runtime_library requires an absolute path or a library soname")
    if s["resource_pool"] not in ("shared", "host"):
        raise ValueError("resource_pool must be shared or host")
    for group in ("owners","direct_owners"):
        if not isinstance(s[group],list) or any(not re.fullmatch(r"[a-z_][a-z0-9_-]{0,30}",v) for v in s[group]):
            raise ValueError("Invalid owner registration")
    if not set(s["direct_owners"])<=set(s["owners"]):
        raise ValueError("Direct users must also be registered owners")
    if not all(Path(s[k]).is_absolute() for k in ("client_bin","npu_smi")):
        raise ValueError("Use absolute executable paths")
    for alias in ("control_ssh","ssh_alias"):
        if s[alias] and not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*",s[alias]):
            raise ValueError("Use an SSH host alias for " + alias)
    if s["snapshot_url"] and not re.match(r"^https?://",s["snapshot_url"]):
        raise ValueError("Use an HTTP(S) base URL for snapshot_url")
    ipaddress.ip_address(s["web_bind"])
    if type(s["web_port"]) is not int or not 1<=s["web_port"]<=65535:
        raise ValueError("Invalid web port")
    return s


SITE = read_site() if CONFIG.exists() else defaults()


EPOCH_FILE = Path("/var/lib/npu-job-scheduler/public/epoch")


def current_epoch():
    """Unmodified installations use the original namespace until their first reset."""
    try:
        value = EPOCH_FILE.read_text().strip()
    except FileNotFoundError:
        return "initial"
    if not re.fullmatch("[0-9a-f]{32}", value):
        raise ValueError("invalid scheduler epoch")
    return value
