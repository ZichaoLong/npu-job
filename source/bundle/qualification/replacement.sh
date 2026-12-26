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
# A target-side device drain after the snapshot must survive recovery.
npu-job admin drain 0
for i in {1..30}; do
    npu-job queue --json | python3 -c 'import json,sys; assert 0 in json.load(sys.stdin)["offline"]' && break
    sleep 1
done
cp "$base/private/control.json" /root/paused-control
# Same-epoch recovery has separate admission constraints. Never move an independent gate.
systemctl stop npu-job-scheduler slurmd slurmctld slurmdbd npu-job-watchdog
gate="$base/admission/maintenance"
printf "other maintenance\n" >"$gate"
if npu-job admin restore "$src" --snapshot "$h" --target-epoch "$old" --apply; then exit 1; fi
printf "other maintenance\n" | cmp - "$gate"
rm "$gate"
# Same row count and sequence, different history. Preview must catch this before writes.
table=npu_lab_slurm_acct.npu_lab_job_table
mariadb -e "UPDATE $table SET id_user=id_user+1"
if npu-job admin restore "$src" > /root/reject 2>&1; then exit 1; fi
grep -q 'divergent native job or step' /root/reject
test ! -e "$gate"
mariadb -e "UPDATE $table SET id_user=id_user-1, mod_time=mod_time+1"
echo NATIVE_DIVERGENCE_RESULT=0
npu-job admin restore "$src" | python3 -c 'import json,sys; assert json.load(sys.stdin)["retained_observations"]["count"]>0'
sha256sum "$base/private/jobs.sqlite" > /root/paused-ledger
if [[ -f $base/private/jobs.sqlite-wal ]]; then sha256sum "$base/private/jobs.sqlite-wal" >> /root/paused-ledger; fi
test ! -e "$gate"
test ! -e "$base/private/replacement.pending"
if npu-job admin restore "$src" --target-epoch "$old" --apply; then exit 1; fi
test ! -e "$gate"
npu-job admin restore "$src" --snapshot "$h" --target-epoch "$old" --apply
printf 'offline replacement: %s\n' "$h" | cmp - "$gate"
sha256sum --quiet -c /root/paused-ledger
cmp /root/paused-control "$base/private/control.json"
systemctl start slurmdbd npu-job-watchdog slurmctld slurmd npu-job-scheduler
sleep 5
if npu-job admin resume; then exit 1; fi
rm "$gate"
npu-job admin accounts | diff /root/source-accounts -
npu-job admin undrain 0
echo TARGET_CONTROL_RESULT=0
echo SAME_EPOCH_RESULT=0
touch "$base/private/replacement.pending"
if ./npu-job-site remove; then exit 1; fi
rm "$base/private/replacement.pending"
out=$(./npu-job-site remove)
arc=$(echo "$out" | python3 -c 'import json,sys;print(json.load(sys.stdin)["archive"])')
test -s "$arc/cold/replacement.json"
echo REMOVAL_ARCHIVE_RESULT=0
./npu-job-site install --profile /root/profile.json
./npu-job-site configure-web --port 8793 --ssh-alias npu-lab01
if id npulabpeer >/dev/null 2>&1; then
    npu-job admin enroll npulabpeer --tier 3
fi
npu-job admin pause
npu-job admin drain 1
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
python3 -c 'import json,sys; assert json.load(open(sys.argv[1]))["offline"] & 2' "$base/private/control.json"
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
