#!/bin/bash
# Prepare a disposable native HCE 2 build tree from the server's signed HCE repositories.
set -euo pipefail
src=$(cd "$(dirname "$0")" && pwd)
tarball=${1:?supply verified slurm-25.11.9.tar.bz2}
printf '%s  %s\n' d238138c6c029045f3764b75f142171266992d07f47970e089fae386b1031cdb "$tarball" | sha256sum -c -
export NPU_JOB_BUILD_ROOT=${NPU_JOB_BUILD_ROOT:-/var/lib/npu-job-buildroot}
rootdir=$NPU_JOB_BUILD_ROOT
mkdir -p "$rootdir"
pkgs=(bash bzip2 coreutils dbus-devel diffutils findutils gawk gcc gcc-c++ grep gzip hwloc-devel json-c-devel libcurl-devel libevent-devel libyaml-devel lua-devel lz4-devel make mariadb-connector-c-devel munge-devel numactl-devel openssl-devel pam-devel perl readline-devel rpm-build sed shadow systemd-devel tar which xz autoconf automake binutils-extra perl-ExtUtils-MakeMaker)
dnf -y --installroot="$rootdir" --releasever=2.0 --setopt=reposdir=/etc/yum.repos.d --disablerepo="*" --enablerepo=base --enablerepo=updates --disableexcludes=all --setopt=gpgcheck=1 --setopt=install_weak_deps=False install "${pkgs[@]}"
if ! chroot "$rootdir" id buildworker >/dev/null 2>&1; then chroot "$rootdir" useradd --system --no-create-home --home-dir /build buildworker; fi
top="$rootdir/build/rpmbuild"
mkdir -p "$top"/{SOURCES,SPECS,BUILD,BUILDROOT,RPMS,SRPMS}
cp "$tarball" "$top/SOURCES/slurm-25.11.9.tar.bz2"
cp "$src"/{task_npu_job.c,site_grant.h,controller.patch,loopback.patch,devices.patch} "$top/SOURCES/"
cp "$src/slurm-npu-job.spec" "$top/SPECS/"
uid=$(chroot "$rootdir" id -u buildworker)
gid=$(chroot "$rootdir" id -g buildworker)
chown -R "$uid:$gid" "$rootdir/build"
bash "$src/build-hce.sh"
