#!/bin/bash
# Called only by live-role.sh in a throwaway guest.
set -euo pipefail
[[ $EUID = 0 && $(hostname -s) = npu-lab01 && $(realpath "$0") = /release/qualification/replacement.sh ]]
grep -qw npu_lab=1 /proc/cmdline
systemd-detect-virt --vm
cd /release
base=/var/lib/npu-job-scheduler
src=/root/replacement-source
old=$(cat "$base/public/epoch")
npu-job admin pause
sleep 3
npu-job admin accounts >/root/source-accounts
history=$(mariadb -NBe 'SELECT COUNT(*) FROM npu_lab_slurm_acct.npu_lab_job_table')
((history >= 3))
npu-job admin backup --cold --portable "$src" >/root/result
h=$(python3 -c 'import json;print(json.load(open("/root/result"))["replacement_sha256"])')
[[ "$h" = "$(sha256sum "$src/replacement.json" | cut -d' ' -f1)" ]]
./npu-job-site remove
./npu-job-site install --profile /root/profile.json
./npu-job-site configure-web --port 8793 --ssh-alias npu-lab01
if id npulabpeer >/dev/null 2>&1; then
    npu-job admin enroll npulabpeer --tier 3
fi
npu-job admin pause
target=$(cat "$base/public/epoch")
[[ "$target" != "$old" ]]
sleep 3
systemctl stop npu-job-scheduler slurmd slurmctld slurmdbd npu-job-watchdog
if npu-job admin restore "$src"; then exit 1; fi
npu-job admin restore "$src" --replacement "$h"
[[ "$target" = "$(cat "$base/public/epoch")" ]]
if npu-job admin restore "$src" --replacement "$h" --source-offline --target-epoch "$old" --apply; then exit 1; fi
npu-job admin restore "$src" --replacement "$h" --source-offline --target-epoch "$target" --apply
[[ "$old" = "$(cat "$base/public/epoch")" ]]
cmp "$src/jobs.sqlite" "$base/private/jobs.sqlite"
test ! -e "$base/private/replacement.pending"
test "$(mariadb -NBe 'SELECT COUNT(*) FROM npu_lab_slurm_acct.npu_lab_job_table')" = "$history"
gate="$base/admission/maintenance"
printf 'offline replacement: %s\n' "$h" | cmp - "$gate"
systemctl start slurmdbd npu-job-watchdog slurmctld slurmd npu-job-scheduler
sleep 5
if npu-job admin resume; then exit 1; fi
printf 'offline replacement: %s\n' "$h" | cmp - "$gate"
rm "$gate"
npu-job queue --json | python3 -c 'import json,sys;q=json.load(sys.stdin);assert q["frozen"] and not q["jobs"]'
npu-job admin accounts | diff /root/source-accounts -
npu-job admin resume
./npu-job-site verify
test "$(mariadb -NBe 'SELECT id FROM unrelated_app.keep_this')" = 17
echo REPLACEMENT_RESULT=0
