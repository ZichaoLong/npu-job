#!/bin/bash
# Exercise the release in a throwaway HCE root. All listeners, PIDs and device nodes are private.
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
release=${2:?supply an unpacked, verified release directory}
mode=${NPU_TEST_RESOURCES:-shared}
export NPU_TEST_DEVICES=${NPU_TEST_DEVICES:-4}
max_devices=$(python3 -B -c 'import sys; sys.path.insert(0, sys.argv[1]); from settings import MAX_DEVICES; print(MAX_DEVICES)' "$release/source")
[[ $NPU_TEST_DEVICES =~ ^[1-9][0-9]?$ ]] && (( NPU_TEST_DEVICES >= 4 && NPU_TEST_DEVICES <= max_devices )) || {
    echo "Use between 4 and $max_devices synthetic devices for this suite" >&2
    exit 2
}
[[ $mode == shared || $mode == host ]] || { echo "NPU_TEST_RESOURCES must be shared or host" >&2; exit 2; }
parents=(/sys/fs/cgroup/devices /sys/fs/cgroup/freezer /sys/fs/cgroup/cpuset /sys/fs/cgroup/memory)
# Stay inside the host's developer pool when it exists. Each test still gets
# its own cgroup namespace with no named pool inside it initially.
[[ ! -d /sys/fs/cgroup/cpuset/npu-job-dev ]] || parents[2]=/sys/fs/cgroup/cpuset/npu-job-dev
[[ ! -d /sys/fs/cgroup/memory/user.slice ]] || parents[3]=/sys/fs/cgroup/memory/user.slice
if [[ $1 == launch ]]; then
    export NPU_PREVIOUS_RELEASE=${3:-}
    rootdir=$(mktemp -d /var/tmp/npu-job-install-lab-XXXXXX)
    group=${rootdir##*/}
    cleanup() {
        for parent in "${parents[@]}"; do
            if [[ -d "$parent/$group" ]]; then find "$parent/$group" -depth -type d -exec rmdir -- {} \; ; fi
        done
        rm -rf -- "$rootdir"
    }
    trap cleanup EXIT
    unshare --mount --pid --fork --net --uts --ipc --propagation private /bin/bash "$0" isolate "$release" "$rootdir" "$group"
    exit
fi
rootdir=$3
group=$4
if [[ $1 == isolate ]]; then
    for parent in "${parents[@]}"; do
        mkdir "$parent/$group"
        if [[ $parent == */cpuset || $parent == */cpuset/* ]]; then
            cat "$parent/cpuset.effective_mems" > "$parent/$group/cpuset.mems"
            cat "$parent/cpuset.effective_cpus" > "$parent/$group/cpuset.cpus"
        fi
        echo 0 > "$parent/$group/cgroup.procs"
    done
    exec unshare --cgroup /bin/bash "$0" scoped "$release" "$rootdir" "$group"
fi
chmod 755 "$rootdir"
mkdir -p "$rootdir"/{usr,etc,dev,sys,proc,opt,root,tmp,run,var/tmp,var/lib,var/log,var/spool,work,release}
for part in bin lib lib64 sbin; do ln -s usr/$part "$rootdir/$part"; done
mount --bind /usr "$rootdir/usr"
mount -o remount,bind,ro "$rootdir/usr"
mount -t tmpfs -o mode=0755 tmpfs "$rootdir/usr/local"
mount -t sysfs -o ro,nosuid,nodev,noexec sysfs "$rootdir/sys"
mount -t tmpfs tmpfs "$rootdir/sys/fs/cgroup"
for c in devices memory cpuset freezer; do
    mkdir "$rootdir/sys/fs/cgroup/$c"
    mount -t cgroup -o "$c" cgroup "$rootdir/sys/fs/cgroup/$c"
done
mount -t proc -o nosuid,nodev,noexec proc "$rootdir/proc"
mount -t tmpfs -o mode=0755 tmpfs "$rootdir/dev"
for name in 'null 3' 'zero 5' 'random 8' 'urandom 9'; do read -r dev minor <<< "$name"; mknod -m 666 "$rootdir/dev/$dev" c 1 "$minor"; done
# The highest device uses /dev/full for an actual read through the grant.
for ((i=0; i<NPU_TEST_DEVICES-1; i++)); do
    mknod -m 600 "$rootdir/dev/davinci$i" c 245 "$i"
done
mknod -m 600 "$rootdir/dev/davinci$((NPU_TEST_DEVICES-1))" c 1 7
for dev in davinci_manager devmm_svm hisi_hdc; do mknod -m 600 "$rootdir/dev/$dev" c 1 3; done
mkdir -p "$rootdir"/dev/{pts,shm}
mount -t devpts -o newinstance,ptmxmode=0666 devpts "$rootdir/dev/pts"
ln -s pts/ptmx "$rootdir/dev/ptmx"
ln -s /proc/self/fd "$rootdir/dev/fd"
ip link set lo up
ip link add lab0 type dummy
ip address add 192.0.2.1/32 dev lab0
ip link set lab0 up
hostname npu-lab01
ln -s ../run "$rootdir/var/run"
mkdir -p "$rootdir"/{etc/munge,etc/default,etc/sysconfig,etc/pam.d,usr/local/bin,root/lab,var/lib/rpm}
cp /etc/{ld.so.cache,localtime,services,protocols,login.defs} "$rootdir/etc/"
cp -L /etc/os-release "$rootdir/etc/os-release"
cp -a /etc/crypto-policies "$rootdir/etc/"
# Clone the read-only host package catalog for real RPM dependency tests and transactions in the lab.
cp -a /var/lib/rpm/{Packages.db,Index.db} "$rootdir/var/lib/rpm/"
grep -E '^(root|nobody|mysql|munge|HwHiAiUser):' /etc/passwd > "$rootdir/etc/passwd"
grep -E '^(root|nobody|mysql|munge|HwHiAiUser):' /etc/group > "$rootdir/etc/group"
# Synthetic development identity local to this disposable node.
echo 'labuser:x:15001:15001:Lab user:/tmp:/bin/bash' >> "$rootdir/etc/passwd"
echo 'labuser:x:15001:' >> "$rootdir/etc/group"
awk -F: '{print $1":!:20000:0:99999:7:::"}' "$rootdir/etc/passwd" > "$rootdir/etc/shadow"
awk -F: '{print $1":!::"}' "$rootdir/etc/group" > "$rootdir/etc/gshadow"
chmod 600 "$rootdir/etc/"{shadow,gshadow}
printf 'passwd: files\ngroup: files\nshadow: files\ngshadow: files\nhosts: files\n' > "$rootdir/etc/nsswitch.conf"
printf '127.0.0.1 localhost npu-lab01\n' > "$rootdir/etc/hosts"
chmod 1777 "$rootdir"/{tmp,var/tmp,dev/shm}
cp -a "$release/." "$rootdir/release/"
if [[ -n ${NPU_PREVIOUS_RELEASE:-} ]]; then
    mkdir "$rootdir/previous"
    cp -a "$NPU_PREVIOUS_RELEASE/." "$rootdir/previous/"
fi
cp "$here"/{role-init.sh,lab-systemctl.py} "$rootdir/root/lab/"
chroot "$rootdir" /bin/bash /root/lab/role-init.sh
