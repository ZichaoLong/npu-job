Name:           slurm-npu-job
Version:        25.11.9
Release:        2.product
Summary:        Slurm workload manager with NPU job dispatch and device grants
License:        GPL-2.0-or-later
URL:            https://slurm.schedmd.com/
Source0:        https://download.schedmd.com/slurm/slurm-%{version}.tar.bz2
Source1:        task_npu_job.c
Source2:        site_grant.h
Patch0:         controller.patch
Patch1:         loopback.patch
Patch2:         devices.patch
%global debug_package %{nil}
%global siteprefix /opt/npu-job-slurm/%{version}
BuildRequires:  dbus-devel systemd-devel gcc gcc-c++ make munge-devel hwloc-devel mariadb-connector-c-devel

%description
Versioned build of the upstream Slurm client, controller, accounting daemon
and compute service. Site configuration and its accounting records are separate.

%prep
%setup -q -n slurm-%{version}
%patch0 -p1
%patch1 -p1
%patch2 -p1
cp %{SOURCE2} src/slurmctld/site_grant.h
sed -i '/^#include "config.h"/a #include "site_grant.h"' src/slurmctld/node_scheduler.c
grep -q '^#include "site_grant.h"' src/slurmctld/node_scheduler.c

%build
./configure --prefix=%{siteprefix} --sysconfdir=/etc/slurm --localstatedir=/var \
    --with-munge=/usr --with-hwloc=/usr --with-mysql_config=/usr/bin \
    --disable-dependency-tracking --without-x11
make -j%{?_smp_build_ncpus}%{!?_smp_build_ncpus:4}
gcc -Wall -O2 -fPIC -shared -I. -I%{_sourcedir} -o task_npu_job.so %{SOURCE1}
gcc -Wall -O2 -fPIC -shared -DNPU_JOB_HOST_RESOURCES -I. -I%{_sourcedir} -o task_npu_job_host.so %{SOURCE1}

%install
make -j%{?_smp_build_ncpus}%{!?_smp_build_ncpus:4} install DESTDIR=%{buildroot}
install -m 0755 task_npu_job.so %{buildroot}%{siteprefix}/lib/slurm/task_npu_job.so
install -m 0755 task_npu_job_host.so %{buildroot}%{siteprefix}/lib/slurm/task_npu_job_host.so
test -f %{buildroot}%{siteprefix}/lib/slurm/cgroup_v2.so
test -f %{buildroot}%{siteprefix}/lib/slurm/accounting_storage_mysql.so
test -f %{buildroot}%{siteprefix}/lib/slurm/job_submit_lua.so

%files
%{siteprefix}
