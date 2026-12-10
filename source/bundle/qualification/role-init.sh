#!/bin/bash
set -euo pipefail
export PATH=/usr/local/bin:/usr/local/sbin:/usr/sbin:/usr/bin:/bin
trap 'echo FAILED_LINE=$LINENO; for f in /run/role-test/*.log; do test ! -f "$f" || tail -9 "$f"; done' ERR
mkdir -p /run/{munge,mariadb,role-test} /var/{lib/{mysql,munge},log/munge}
if [[ ${NPU_TEST_RESOURCES:-shared} == shared ]]; then
    mkdir -p /sys/fs/cgroup/cpuset/npu-job-dev /sys/fs/cgroup/memory/user.slice
    cat /sys/fs/cgroup/cpuset/cpuset.mems > /sys/fs/cgroup/cpuset/npu-job-dev/cpuset.mems
    cat /sys/fs/cgroup/cpuset/cpuset.cpus > /sys/fs/cgroup/cpuset/npu-job-dev/cpuset.cpus
    echo 2147483648 > /sys/fs/cgroup/memory/user.slice/memory.limit_in_bytes
else
    test ! -e /sys/fs/cgroup/cpuset/npu-job-dev
    test ! -e /sys/fs/cgroup/memory/user.slice
fi
install -m 0755 /root/lab/lab-systemctl.py /usr/local/bin/systemctl
# The private test has synthetic nodes and no running udev manager.
printf '#!/bin/sh\ntest "$*" = "control --reload"\n' > /usr/local/bin/udevadm
chmod 755 /usr/local/bin/udevadm
printf '#!/bin/sh\ncat /run/test-driver-table\n' > /usr/local/bin/npu-smi
chmod 755 /usr/local/bin/npu-smi
for ((i=0; i<NPU_TEST_DEVICES; i++)); do printf '| %s ModelX | health | ok |\n| 0  %s | 0000:01:00.0 | 0 0 / 0 0 / 64000 |\n' "$i" "$i"; done > /run/test-driver-table
printf '| NPU Chip | Process id | Process name | Usage |\n' >> /run/test-driver-table
for ((i=0; i<NPU_TEST_DEVICES; i++)); do printf '| No running processes found in NPU %s |\n' "$i"; done >> /run/test-driver-table
if rpm -q slurm-npu-job >/dev/null; then rpm -e --justdb --nodeps slurm-npu-job; fi
chown -R munge:munge /etc/munge /run/munge /var/lib/munge /var/log/munge
head -c 1024 /dev/urandom > /etc/munge/munge.key
chown munge:munge /etc/munge/munge.key
chmod 400 /etc/munge/munge.key
setpriv --reuid=munge --regid=munge --init-groups munged --force
chown mysql:mysql /var/lib/mysql /run/mariadb
mariadb-install-db --no-defaults --user=mysql --datadir=/var/lib/mysql >/tmp/init-db.log 2>&1 || { cat /tmp/init-db.log; exit 1; }
mariadbd --no-defaults --user=mysql --datadir=/var/lib/mysql --innodb-buffer-pool-size=64M --skip-networking --socket=/var/lib/mysql/mysql.sock --pid-file=/run/mariadb/pid >/tmp/database.log 2>&1 &
for i in {1..100}; do mariadb-admin ping >/dev/null 2>&1 && break; sleep .1; done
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
if [[ -d /previous ]]; then
    /previous/npu-job-site install --profile /root/profile.json
    /previous/npu-job-site verify
    npu-job admin open labuser
    # A backend upgrade must safely decline while a held job is registered.
    hold=$(cd /tmp && setpriv --reuid=labuser --regid=labuser --init-groups sbatch --parsable --gres=npu:1 --hold --wrap=true)
    if /release/npu-job-site update-policy >/tmp/update-busy.log 2>&1; then exit 1; fi
    grep -q 'jobs remain' /tmp/update-busy.log
    scontrol -o show job "$hold" | grep -q 'JobState=PENDING '
    test ! -e /var/lib/npu-job-scheduler/admission/maintenance
    scancel "$hold"
    for i in {1..40}; do npu-job queue --json | python3 -c 'import json,sys;sys.exit(bool(json.load(sys.stdin)["jobs"]))' && break; sleep .25; done
    /release/npu-job-site update-policy
    /release/npu-job-site update-policy
    npu-job admin accounts | grep -q standard
    /release/npu-job-site update-policy --revert
    /previous/npu-job-site verify
    npu-job admin accounts | grep -q standard
    /release/npu-job-site update-policy
    echo POLICY_UPGRADE_REVERT_RESULT=0
fi
cd /release
./npu-job-site preflight --profile /root/profile.json
./npu-job-site install --profile /root/profile.json
./npu-job-site install --profile /root/profile.json
./npu-job-site verify
./npu-job-site configure-web --port 8793 --ssh-alias npu-lab01
curl --noproxy '*' -fsS http://127.0.0.1:8793/api/status >/dev/null
mkdir -p /tmp/frontend-fixture/api
curl -fsS http://127.0.0.1:8793/api/status > /tmp/frontend-fixture/api/status
curl -fsS http://127.0.0.1:8793/api/queue > /tmp/frontend-fixture/api/queue
npu-job admin open labuser
python3 -B /release/qualification/resource-placement.py
python3 -B /release/qualification/interactive-limit.py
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
test -s "$arc/cold/jobs.sqlite" && test -s "$arc/state.tar" && test -s "$arc/accounting.sql"
test ! -e "$arc/cold/admission/maintenance"
if rpm -q slurm-npu-job; then exit 1; fi
test ! -e /etc/slurm/slurm.conf && test ! -e /usr/local/bin/npu-job && test ! -e /var/lib/npu-job-scheduler && test ! -e /opt/npu-job-slurm/25.11.9
getfacl -p /dev/davinci[0-9]* /dev/{davinci_manager,devmm_svm,hisi_hdc} | diff /root/original.acl -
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
