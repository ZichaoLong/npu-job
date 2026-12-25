#!/bin/bash
# Disposable HCE synthetic device lab only. Invoked after installing the standalone role.
set -euo pipefail
[[ $EUID = 0 && $(hostname -s) = npu-lab01 && $(realpath "$0") = /release/qualification/access-modes.sh ]]
grep -qw npu_lab=1 /proc/cmdline
systemd-detect-virt --vm
cd /tmp
base=/var/lib/npu-job-scheduler
adm=$base/admission
dev=/dev/davinci$((NPU_TEST_DEVICES-1))
function as_lab {
    setpriv --reuid=labuser --regid=labuser --init-groups "$@"
}
function reject {
    if "$@" > /run/reject.log 2>&1; then echo "unexpected success $*"; exit 1; fi
    cat /run/reject.log
}
function switch_access {
    local token
    token=$(npu-job admin access "$1" --dry-run | python3 -c 'import json,sys; print(json.load(sys.stdin)["confirm"])')
    npu-job admin access "$1" --confirm "$token"
}
function assert_direct {
    npu-job admin access | python3 -c 'import json,sys; d=json.load(sys.stdin); assert d["mode"]=="direct" and d["healthy"], d'
}
function reject_submit {
    reject as_lab sbatch --gres=npu:1 --wrap=true
    grep -q 'scheduled access disabled' /run/reject.log
}
npu-job admin pause
sleep 3
npu-job admin accounts >/run/before-access
reject as_lab npu-job admin direct grant labuser
reject npu-job admin direct grant labuser
reject npu-job admin access direct --dry-run --require-shared
reject npu-job admin access direct --confirm bad
switch_access direct
reject_submit
reject npu-job admin resume
reject npu-job admin reset
reject /release/npu-job-site remove
reject npu-job admin direct grant root
id guestuser || useradd -m guestuser
npu-job admin direct grant guestuser --dry-run
! setpriv --reuid=guestuser --regid=guestuser --init-groups test -r "$dev"
npu-job admin direct grant guestuser
npu-job admin direct grant labuser
npu-job admin direct grant labuser
assert_direct
setpriv --reuid=guestuser --regid=guestuser --init-groups test -w "$dev"
as_lab npu-job policy --json | python3 -c 'import sys,json; d=json.load(sys.stdin)["access"]; assert d["submission"]=="denied" and d["direct_device_access"]=="allowed",d'
as_lab bash -c 'exec 9<"$1"; touch /tmp/device-held; sleep 40' _ "$dev" &
holder=$!
for i in {1..20}; do test -e /tmp/device-held && break; sleep .2; done
test -e /tmp/device-held
reject npu-job admin direct revoke labuser
grep -q 'device handle' /run/reject.log
reject npu-job admin access scheduled --dry-run
wait "$holder"
npu-job admin direct revoke guestuser
reject setpriv --reuid=guestuser --regid=guestuser --init-groups test -r "$dev"
assert_direct
npu-job admin accounts | diff /run/before-access -
/release/npu-job-site verify
if grep -qw cold /proc/cmdline; then
    cp /run/test-driver-table /root/table
    echo COLD_READY
    exit 0
fi
# An interrupted update or new udev instance cannot reopen submissions.
setfacl -x u:labuser "$dev"
npu-job admin access | python3 -c 'import json,sys; assert not json.load(sys.stdin)["healthy"]'
reject_submit
switch_access direct
assert_direct
switch_access scheduled
npu-job admin access | python3 -c 'import json,sys; d=json.load(sys.stdin); assert d["healthy"] and not d["applied"] and "labuser" in d["roster"]'
reject as_lab test -r "$dev"
npu-job admin direct revoke labuser
npu-job admin accounts | diff /run/before-access -
npu-job queue --json | python3 -c 'import json,sys; assert json.load(sys.stdin)["frozen"]'
mv "$adm/access" "$adm/held"
reject_submit
reject npu-job admin resume
mv "$adm/held" "$adm/access"
npu-job admin resume
echo ACCESS_MODES_RESULT=0
