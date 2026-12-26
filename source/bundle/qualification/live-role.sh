#!/bin/bash
# Destructive: disposable HCE VM with systemd, synthetic accounts, no hardware passthrough.
set -euo pipefail
export PATH=/usr/local/bin:/usr/local/sbin:/usr/sbin:/usr/bin:/bin
[[ $EUID = 0 && $(hostname -s) = npu-lab01 && $(realpath "$0") = /release/qualification/live-role.sh ]]
grep -qw npu_lab=1 /proc/cmdline
test -e /sys/fs/cgroup/cgroup.controllers
systemd-detect-virt --vm
id labuser
if rpm -q slurm-npu-job || command -v npu-smi || compgen -G '/dev/davinci*' || test -e /etc/slurm/slurm.conf; then
    echo "Expected a pristine test VM" >&2
    exit 2
fi
cd /release
release=/release
mode=${NPU_TEST_RESOURCES:-shared}
export NPU_TEST_DEVICES=${NPU_TEST_DEVICES:-4}
max_devices=$(python3 -B -c 'import sys; sys.path.insert(0, sys.argv[1]); from settings import MAX_DEVICES; print(MAX_DEVICES)' "$release/source")
[[ $NPU_TEST_DEVICES =~ ^[1-9][0-9]?$ ]] && (( NPU_TEST_DEVICES >= 4 && NPU_TEST_DEVICES <= max_devices )) || {
    echo "Use between 4 and $max_devices synthetic devices for this suite" >&2
    exit 2
}
[[ $mode == shared || $mode == host ]] || { echo "NPU_TEST_RESOURCES must be shared or host" >&2; exit 2; }

export NPU_TEST_RESOURCES=$mode
systemctl enable --now munge mariadb
mkdir -p /run/role-test /root/lab
for ((i=0; i<NPU_TEST_DEVICES-1; i++)); do
    mknod -m 600 "/dev/davinci$i" c 245 "$i"
done
mknod -m 600 "/dev/davinci$((NPU_TEST_DEVICES-1))" c 1 7
minor=200
for dev in davinci_manager devmm_svm hisi_hdc; do
    mknod -m 600 "/dev/$dev" c 245 "$minor"
    minor=$((minor+1))
done
printf '#!/bin/sh\ncat /run/test-driver-table\n' > /usr/local/bin/npu-smi
chmod 755 /usr/local/bin/npu-smi
for ((i=0; i<NPU_TEST_DEVICES; i++)); do printf '| %s ModelX | health | ok |\n| 0  %s | 0000:01:00.0 | 0 0 / 0 0 / 64000 |\n' "$i" "$i"; done > /run/test-driver-table
printf '| NPU Chip | Process id | Process name | Usage |\n' >> /run/test-driver-table
for ((i=0; i<NPU_TEST_DEVICES; i++)); do printf '| No running processes found in NPU %s |\n' "$i"; done >> /run/test-driver-table
mariadb -e 'CREATE DATABASE unrelated_app; CREATE TABLE unrelated_app.keep_this (id INTEGER); INSERT INTO unrelated_app.keep_this VALUES(17)'
mkdir -p /tmp/native-inventory
(cd /tmp/native-inventory && rpm2cpio /release/artifacts/*.rpm | cpio -idm --quiet)
LD_LIBRARY_PATH=/tmp/native-inventory/opt/npu-job-slurm/25.11.9/lib/slurm:/tmp/native-inventory/opt/npu-job-slurm/25.11.9/lib python3 - <<'PY'
import json
import os
from pathlib import Path
import re
import subprocess
p=json.loads(Path("/release/profiles/standalone.json").read_text())
line = subprocess.check_output(["/tmp/native-inventory/opt/npu-job-slurm/25.11.9/sbin/slurmd", "-C"], text=True).splitlines()[0]
detected = dict(re.findall(r"(\w+)=(\d+)", line))
p["topology"] = {key: int(detected[key]) for key in p["topology"]}
p["topology"]["RealMemory"] = max(1, p["topology"]["RealMemory"] - 128)
p["site"].update(cluster="npu_lab",node="npu-lab01",devices=int(os.environ["NPU_TEST_DEVICES"]),owners=["labuser"],direct_owners=[])
p["site"]["resource_pool"] = os.environ.get("NPU_TEST_RESOURCES", "shared")
Path("/root/profile.json").write_text(json.dumps(p))
PY
getfacl -p /dev/davinci[0-9]* /dev/{davinci_manager,devmm_svm,hisi_hdc} > /root/original.acl
cd /release
./npu-job-site preflight --profile /root/profile.json
if [[ ${NPU_TEST_MIGRATION:-0} == 1 ]]; then
    bash -x /release/qualification/migrate-access.sh
    exit 0
fi
if [[ ${NPU_TEST_UPGRADE:-0} == 1 ]]; then
    # Provision /previous from the separately verified 2.7.1 archive in this VM.
    (cd /previous && sha256sum --quiet -c SHA256SUMS && ./npu-job-site install --profile /root/profile.json)
    test "$(npu-job --version)" = "npu-job 2.7.1"
    npu-job admin pause
    npu-job admin accounts >/run/role-test/accounts-before
    old_epoch=$(cat /var/lib/npu-job-scheduler/public/epoch)
    ./npu-job-site update-policy
    ./npu-job-site verify
    ./npu-job-site update-policy --revert
    /previous/npu-job-site verify
    test "$(npu-job --version)" = "npu-job 2.7.1"
    ./npu-job-site update-policy
    test "$(npu-job --version)" = "npu-job 2.8.0"
    test "$old_epoch" = "$(cat /var/lib/npu-job-scheduler/public/epoch)"
    npu-job admin accounts | diff /run/role-test/accounts-before -
    npu-job queue --json | python3 -c 'import json,sys;q=json.load(sys.stdin);assert q["frozen"] and q["version"]=="1.1.0"'
    npu-job admin resume
    echo POLICY_UPDATE_REVERT_RESULT=0
else
    ./npu-job-site install --profile /root/profile.json
fi
./npu-job-site install --profile /root/profile.json
./npu-job-site verify
./npu-job-site configure-web --port 8793 --ssh-alias npu-lab01
curl --noproxy '*' -fsS http://127.0.0.1:8793/api/status >/dev/null
mkdir -p /tmp/frontend-fixture/api
curl -fsS http://127.0.0.1:8793/api/status > /tmp/frontend-fixture/api/status
curl -fsS http://127.0.0.1:8793/api/queue > /tmp/frontend-fixture/api/queue
npu-job admin open labuser
# This lab has no UDA driver. Enabling the check must block all new Devices.
npu-job admin pause
npu-job admin sharing-check on
python3 -B /release/qualification/sharing-check.py on
npu-job admin sharing-check off
python3 -B /release/qualification/sharing-check.py off
npu-job admin resume
if [[ ${NPU_TEST_REPLACEMENT:-0} == 1 ]]; then
    useradd -m npulabpeer
    npu-job admin enroll npulabpeer --tier 3
    python3 -B /release/qualification/native-array.py
    bash -x /release/qualification/replacement.sh
    exit 0
fi
if [[ ${NPU_TEST_ACCESS:-0} == 1 ]]; then
    bash -x /release/qualification/access-modes.sh
    if grep -qw cold /proc/cmdline; then exit 0; fi
fi
python3 -B /release/qualification/resource-placement.py
python3 -B /release/qualification/interactive-limit.py
python3 -B /release/qualification/primary-sessions.py
python3 -B /release/qualification/native-array.py
python3 -B /release/qualification/window-receipts.py
j=$(cd /tmp && setpriv --reuid=labuser --regid=labuser --init-groups sbatch --parsable --gres=npu:1 --hold --wrap=true)
scontrol -o show job "$j" | grep -q 'QOS=standard '
if ./npu-job-site remove >/tmp/busy.log 2>&1; then exit 1; fi
grep -q 'jobs remain' /tmp/busy.log
test ! -e /var/lib/npu-job-scheduler/admission/maintenance
scancel "$j"
for i in {1..40}; do npu-job queue --json | python3 -c 'import json,sys;sys.exit(bool(json.load(sys.stdin)["jobs"]))' && break; sleep .25; done
out=$(./npu-job-site remove); echo "$out"
arc=$(echo "$out" | python3 -c 'import sys,json;print(json.load(sys.stdin)["archive"])')
test -s "$arc/cold/replacement.json" && test -s "$arc/cold/jobs.sqlite" && test -s "$arc/state.tar" && test -s "$arc/accounting.sql"
test ! -e "$arc/cold/admission/maintenance"
if rpm -q slurm-npu-job; then exit 1; fi
test ! -e /etc/slurm/slurm.conf && test ! -e /usr/local/bin/npu-job && test ! -e /var/lib/npu-job-scheduler && test ! -e /opt/npu-job-slurm/25.11.9
getfacl -p /dev/davinci[0-9]* /dev/{davinci_manager,devmm_svm,hisi_hdc} | diff /root/original.acl -
if systemctl is-active --quiet slurmstepd.scope; then exit 1; fi
if id slurm; then exit 1; fi
if getent group npu-job-device; then exit 1; fi
mariadb -NB --raw -e "SELECT User, Host, Db FROM mysql.db; SHOW DATABASES; SELECT User,Host FROM mysql.user WHERE User='slurm'"
test "$(mariadb -NBe 'SELECT id FROM unrelated_app.keep_this')" = 17
test "$(mariadb -NBe "SELECT COUNT(*) FROM information_schema.schemata WHERE schema_name='npu_lab_slurm_acct'")" = 0
test "$(mariadb -NBe "SELECT COUNT(*) FROM mysql.user WHERE user='slurm' AND host='localhost'")" = 0
munge -n | unmunge >/dev/null
./npu-job-site remove
echo ROLE_INSTALL_REMOVE_RESULT=0

# Verify rollback when the RPM installed but the declared CPU layout fails before native startup.
python3 - <<'PY2'
from pathlib import Path
import json
p=json.loads(Path("/root/profile.json").read_text())
p["topology"]["RealMemory"] *= 2
Path("/root/wrong-topology.json").write_text(json.dumps(p))
PY2
if ./npu-job-site install --profile /root/wrong-topology.json >/tmp/wrong.log 2>&1; then exit 1; fi
grep -q 'slurmd -C differs' /tmp/wrong.log
./npu-job-site rollback
if rpm -q slurm-npu-job; then exit 1; fi
if getent group npu-job-device; then exit 1; fi
test "$(mariadb -NBe 'SELECT id FROM unrelated_app.keep_this')" = 17
echo ROLE_PARTIAL_ROLLBACK_RESULT=0

# Install and withdraw the login-only service using an isolated HTTP fixture of the actual snapshots.
python3 -m http.server 18788 --bind 127.0.0.1 --directory /tmp/frontend-fixture >/tmp/frontend-fixture.log 2>&1 &
front_pid=$!
for i in {1..20}; do curl -fsS http://127.0.0.1:18788/api/status >/dev/null 2>&1 && break; sleep .1; done
python3 - <<'PY2'
import json
import os
from pathlib import Path
p=json.loads(Path("/release/profiles/login.json").read_text())
p["site"].update(cluster="npu_lab",devices=int(os.environ["NPU_TEST_DEVICES"]),ssh_alias="npu-login")
Path("/root/frontend.json").write_text(json.dumps(p))
PY2
./npu-job-site install --profile /root/frontend.json
./npu-job-site install --profile /root/frontend.json
./npu-job-site verify
npu-job status --json | python3 -c 'import json,os,sys; assert json.load(sys.stdin)["queue"]["device_count"]==int(os.environ["NPU_TEST_DEVICES"])'
./npu-job-site remove
test ! -e /usr/local/bin/npu-job && test ! -e /etc/systemd/system/npu-job-web.service
test "$(mariadb -NBe 'SELECT id FROM unrelated_app.keep_this')" = 17
kill "$front_pid"
echo LOGIN_ROLE_LIFECYCLE_RESULT=0
