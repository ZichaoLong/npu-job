#!/bin/bash
# Run in an already populated, dedicated native HCE build root.
set -euo pipefail
rootdir=${NPU_JOB_BUILD_ROOT:-/var/lib/npu-job-buildroot}
if [[ ${1:-} != isolated ]]; then
    exec unshare --mount --uts --pid --fork --propagation private /bin/bash "$0" isolated
fi
hostname npu-job-builder
mount -t proc proc "$rootdir/proc"
mount -t tmpfs -o mode=0755 tmpfs "$rootdir/dev"
for node in null zero random urandom; do
    touch "$rootdir/dev/$node"
    mount --bind "/dev/$node" "$rootdir/dev/$node"
done
chroot --userspec=buildworker:buildworker "$rootdir" /bin/bash -c \
    'cd /build && nice -n 10 rpmbuild -bb --define "_buildhost npu-job-builder" --define "_smp_build_ncpus 8" --define "_topdir /build/rpmbuild" /build/rpmbuild/SPECS/slurm-npu-job.spec'
