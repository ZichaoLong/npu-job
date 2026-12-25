#!/bin/bash
# Called only by the synthetic HCE qualification harness.
set -euo pipefail
[[ $EUID = 0 && $(hostname -s) = npu-lab01 && $(realpath "$0") = /release/qualification/migrate-access.sh ]]
grep -qw npu_lab=1 /proc/cmdline
systemd-detect-virt --vm
cd /release
base=/var/lib/npu-job-scheduler
gate=$base/admission/maintenance
rule=/etc/udev/rules.d/99-zz-lab.rules
useradd -m guestuser
python3 - <<'PY'
import json
p=json.load(open("/root/profile.json"))
p["site"]["direct_owners"]=["labuser"]
json.dump(p,open("/root/profile.json","w"))
PY
python3 /previous/host/devices/render-rule.py /root/profile.json > "$rule"
setfacl -m u:labuser:rw- /dev/davinci* /dev/devmm_svm /dev/hisi_hdc
(cd /previous && sha256sum --quiet -c SHA256SUMS && ./npu-job-site install --profile /root/profile.json)
npu-job admin pause
npu-job admin accounts >/run/role-test/accounts-before
old_epoch=$(cat "$base/public/epoch")
printf 'direct-use lab\n' > "$gate"
chown root:slurm "$gate"
chmod 640 "$gate"
install -m 600 "$gate" /root/maintenance
setfacl -m u:guestuser:rw- /dev/davinci* /dev/devmm_svm /dev/hisi_hdc
sleep 3
/usr/bin/python3 -EsB /release/source/admin.py backup --cold --keep-maintenance /root/maintenance /root/before
cmp /root/maintenance "$gate"
test -s /root/before/accounting.sql
test -s /root/before/jobs.sqlite
test ! -e /root/before/admission/maintenance
sleep 3
args=(prepare-access --profile /root/profile.json --rule "$rule" --keep-maintenance /root/maintenance)
if ./npu-job-site "${args[@]}" --dry-run; then exit 1; fi
args+=(--adopt guestuser)
token=$(./npu-job-site "${args[@]}" --dry-run | python3 -c 'import json,sys; print(json.load(sys.stdin)["confirm"])')
./npu-job-site "${args[@]}" --confirm "$token"
if ./npu-job-site update-policy; then exit 1; fi
for flag in '' '--revert' ''; do
    ./npu-job-site update-policy --keep-maintenance /root/maintenance $flag
    cmp /root/maintenance "$gate"
    test "$(stat -c %U:%G:%a "$gate")" = root:slurm:640
    test "$old_epoch" = "$(cat "$base/public/epoch")"
    npu-job admin accounts | diff /run/role-test/accounts-before -
    if [[ -n $flag ]]; then /previous/npu-job-site verify; else ./npu-job-site verify; fi
done
npu-job admin access | python3 -c 'import json,sys; d=json.load(sys.stdin); assert d["healthy"] and not d["applied"] and sorted(d["roster"])==["guestuser","labuser"],d'
# Explicitly retire only this lab's gate, after checking preservation through rollback.
cmp /root/maintenance "$gate"
rm "$gate"
npu-job admin direct revoke labuser
npu-job admin direct revoke guestuser
npu-job admin resume
echo ACCESS_UPGRADE_REVERT_RESULT=0
