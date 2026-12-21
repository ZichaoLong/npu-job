# 新机准备与主机资源

## 基础环境

计算节点使用 HCE 2.0 aarch64、Python 3.9+、systemd、CANN 兼容驱动及统一 cgroup v2。需要内核支持 cgroup 设备 BPF、冻结、CPU 集合与内存控制。用 `stat -fc %T /sys/fs/cgroup` 核对 `cgroup2fs`，`/proc/1/cgroup` 应仅有 `0::/init.scope`，`findmnt -t cgroup` 应无输出。核对 `hostname -s`、`lscpu -e=CPU,NODE,CORE`、`free -m`、`npu-smi info` 和 `/dev/davinci*`。按设备和 CPU 清单填写 profile。站点 `npu_smi` 支持绝对路径。RealMemory 以 MiB 填写，安装器会用 `slurmd -C` 复查。

从 HCE 签名仓库准备 ACL 工具、MUNGE、MariaDB 服务和 RPM 运行依赖。新机示例在 root 下执行，沿用现有 MUNGE 密钥或现有数据库时保留它们的身份与数据。MariaDB 需允许数据库所在主机的 root 通过 Unix socket 管理本站专库。

```bash
dnf install acl munge mariadb-server
test -s /etc/munge/munge.key || /usr/sbin/create-munge-key
systemctl enable --now munge mariadb
munge -n | unmunge
mariadb --protocol=socket -e 'SELECT 1'
rpm -U --test artifacts/slurm-npu-job-25.11.9-2.product.aarch64.rpm
```

RPM 测试会列出仍需安装的发行版依赖；由目标机的签名仓库提供。Slurm 和站点组件交给发行包的 `npu-job-site install` 管理。MariaDB 的网络监听和 MUNGE 密钥分发由主机管理员设置。

## 作业外设备访问

新机管理员在 profile 的 `direct_owners` 明确列出可直用 Device 的普通用户，空数组代表普通账户全部经调度。名单中的用户也须列入 `owners`，并已存在于系统中。Slurm 内临时获准使用 `primary` 的账户仍须通过作业获配设备，作业外直用权限由 `direct_owners` 单独授予。基础 udev 规则由主机持有，站点再增加仅供获配作业使用的空组 ACL。作业间按 Device 隔离。直用进程可能与调度作业共卡。

在相同驱动的新机上，先确认厂商属主和属组 `HwHiAiUser`、设备子系统和控制设备名称。安装发行包前在空闲设备上执行下列步骤。若现场已有规则，先保存并核对其所有者和用途。

```bash
getfacl -p /dev/davinci[0-9]* /dev/davinci_manager /dev/devmm_svm /dev/hisi_hdc > /root/npu-before.acl
python3 host/devices/render-rule.py /root/npu-job-profile.json > /root/npu-base.rules
install -m 0644 /root/npu-base.rules /etc/udev/rules.d/99-zz-npu-job-access.rules
udevadm control --reload
for node in /dev/davinci[0-9]* /dev/davinci_manager /dev/devmm_svm /dev/hisi_hdc; do
    udevadm trigger --action=change "/sys$(udevadm info -q path -n "$node")"
done
udevadm settle
getfacl -p /dev/davinci0 /dev/davinci_manager
```

检查普通账户的 SSH、编辑器和用户服务进程的设备权限。正常登录应按基础名单执行，作业步只获配申请的 Device。站点退役会恢复主机直用名单，默认采用安装时的 ACL。使用 [configure-direct](admin.md#变更作业外设备直用权限) 更新过名单时，以最近一次更新成功的基线为准。若同时退出主机基线，恢复该规则之前的版本、重载 udev，再按 `setfacl --restore=/root/npu-before.acl` 恢复已核对的设备。

## CPU 与主存的两种部署

| site.resource_pool | 调度任务的 CPU 和主存 | 登录进程 |
|---|---|---|
| `host` | Slurm 与作业步在 `system.slice` 下，站点只管理 Device | 遵循主机原有策略 |
| `shared` | 和开发会话共同继承 `user.slice` 的 CPU 集合和内存总限 | 主机管理员通过 PAM 和用户服务入口把开发进程放进同一池 |

两种模式都核对设备凭据。作业步在对应 slice 的 `slurmstepd.scope/job_*/step_*/user/task_*` 内，由 Slurm 通过 cgroup BPF 管理设备。主机上的状态核对需要从完整的 cgroup 命名空间执行。模式是安装参数。现有节点更换模式时先排空，在维护窗口退役并按新 profile 安装，需要保留的账户及计账数据按管理员手册保存恢复。

### 配置共享开发池

先用 `lscpu -e=CPU,NODE,CORE` 确认 CPU 与 NUMA 的对应关系。按节点预留系统核，按主存容量填写开发池硬上限与告警值。`host/shared-pool/pool.json` 给出示例。创建开发组 `devusers` 并登记开发用户后，再装 cpuset 服务、PAM 模块和内存限制。

```bash
cd host/shared-pool
install -d /etc/npu-job-host /usr/local/libexec/npu-job-host /etc/systemd/system/user.slice.d
install -m 0644 pool.json /etc/npu-job-host/pool.json
vi /etc/npu-job-host/pool.json
install -m 0644 memory_policy.py /usr/local/libexec/npu-job-host/
install -m 0755 npu-job-devpool /usr/local/libexec/npu-job-host/
install -m 0644 npu-job-dev-cpuset.service npu-job-devpool-monitor.service /etc/systemd/system/
hard=$(python3 -c 'import json; print(int(json.load(open("/etc/npu-job-host/pool.json"))["hard_gib"]))')
cpus=$(/usr/local/libexec/npu-job-host/npu-job-devpool cpus)
sed "s/@HARD_GIB@/$hard/g;s/@CPUS@/$cpus/g" user.slice.conf > /etc/systemd/system/user.slice.d/75-npu-pool.conf
build=$(mktemp -d)
gcc -O2 -Wall -fPIC -shared -o "$build/pam_npu_job_devpool.so" pam_npu_job_devpool.c -lpam -lsystemd
install -m 0755 "$build/pam_npu_job_devpool.so" /usr/lib64/security/
rm "$build/pam_npu_job_devpool.so"
rmdir "$build"
install -d /etc/systemd/system/{user@.service.d,user@0.service.d}
install -m 0644 user-manager.conf /etc/systemd/system/user@.service.d/75-npu-delegate.conf
install -m 0644 require-pool.conf /etc/systemd/system/user@.service.d/76-npu-pool.conf
install -m 0644 root-user-manager.conf /etc/systemd/system/user@0.service.d/75-npu-root.conf
ln -s /dev/null /etc/systemd/system/user@0.service.d/76-npu-pool.conf
install -m 0644 npu-job-dev-pool npu-job-dev-service /etc/pam.d/
systemctl daemon-reload
systemctl enable --now npu-job-dev-cpuset.service npu-job-devpool-monitor.service
```

编译 PAM 模块需要 gcc、pam-devel 和 systemd-devel。新主机会话栈先备份并留一条独立 root 会话。对照 HCE 的 `password-auth`、`system-auth`、`system-auth-su`、`runuser`，在开发会话放置完成处加入 `session include npu-job-dev-pool`。若要让 root 登录进入系统预留范围，可在实际启用的 `pam_systemd.so` 行前放 `session [success=1 default=ignore] pam_succeed_if.so quiet uid = 0`，并用 `root-user-manager.conf` 作为 `user@0.service.d/` 的服务覆盖。管理员替开发账户启动的系统服务需设置 `Slice=user-<UID>.slice` 和合适的 `PAMName`。上述入口取决于目标机 PAM 栈，逐一核对新登录、root 救援会话及用户服务的 `/proc/PID/cgroup` 和 `Cpus_allowed_list`。

用 `/usr/local/libexec/npu-job-host/npu-job-devpool check` 核对 `/sys/fs/cgroup/user.slice/` 下的 `memory.max`、`memory.high` 和 `cpuset.cpus.effective`。部分 systemd 版本会接受 AllowedCPUs 但没有设置实际掩码，启动服务会补齐 cpuset 控制器并核验。普通开发会话先交给 logind，在已归组时保留子组。缺少原生会话的入口由 PAM 申请瞬态 scope，验证失败则拒绝开发会话。启动开发服务前也应添加 `require-pool.conf`。

`status` 查看总量，`audit` 检查仍活跃的开发进程和映射 UID。监控通常每秒读取，达到告警线或进入压力区后每隔约 150 毫秒读取 `memory.current` 与 `memory.events`，跨过告警值、硬限命中计数或 OOM 计数变化时记录日志。每 15 分钟由独立子进程检查归组。主循环完成快照后向 systemd 报告心跳，失去心跳 15 秒触发看门狗。服务失败后 2 秒重试，退出及启动时复核临时限速记录。两次采样之间的短时用量尖峰可能漏报。告警线不施加节流。tmpfs 页面参与计费，已有进程与已分配页面需另行核对。核对 `vm.panic_on_oom=0`，使内存超限时由内核在受限组内回收进程。退出主机预留前放宽限制、恢复自己备份的 PAM 栈和服务覆盖，重新验证 root 与开发用户登录，再撤下模块与资源池服务。

## 登录提示

在 SSH 登录 shell 和编辑器交互终端实际加载的启动文件中引用[提示脚本](../host/login/npu-job-notice.sh)。脚本从站点配置读取网页端口，展示提交、队列及 SSH 或 VS Code 端口转发方法。每个交互 shell 显示一次。

## 主存公平管理

可选组件随 host/shared-pool 发行，由主机管理员安装。先升级作业系统再更新监控。旧版 pool.json 省略 memory_policy 时默认关闭。按样例指定 account_gib、device_gib、pressure_margin_gib 和 critical_margin_gib。两个余量对应高压和严重压力，两者应小于池上限，前者大于后者。启动前核对新开户后的基础额度总和。需要统一层级、memory 控制器、pidfd、Python 3.9 或以上和可信的本地分配记录。

将 mode 设为 observe 并重启 npu-job-devpool-monitor.service，核对 /run/npu-job-devpool/memory.json 和 journal。普通登录、用户服务、镜像和真实作业核验通过后，设为 enforce 并重启监控。off 关闭自动处置，开发池上限继续生效。退役前先切换到 off，停止监控，核验 throttle.json 已移除，再成套还原主机侧程序、PAM 模块、配置和服务单元。勿在正在使用的父组直接下调硬上限。

普通文件缓存及等待写回的页不会单独触发终止。临时 memory.high 仅对选中的组生效，退出后按组身份及原值恢复。监控在压力持续时重新核验账户、进程身份和分配轮次。主存压力事件保存在 journal，最近记录另存 events.json。进程树、共享页和锁页内存归属可能不完整。残留 tmpfs 需独立巡检，内核 OOM 仍有可能先发生。

监控双向核对当前分配和作业控制组。出现时间差时，未配对项先列在 memory.json 的 pending，持续 3 秒再列入 unknown。监控不会用未核实的分配作处置目标。目标消失或调度器拒绝时撤销自己的限速并重新采样。压力下没有可核实目标时，检查 reason 和 events.json 的 unresolved 事件。同一原因和目标的重复日志限频。若服务反复失败，检查配置、控制器、分配记录和 journal，不要删除限速记录。

### 作业外处置范围

监控按账户正超额合计排序，在选中的账户内优先处理超额最大的可核验负载。作业只通过调度器处置，需匹配当前分配轮次。作业外按匿名常驻量选择一个进程或同一父进程、进程组、可执行文件和控制组的并行进程，并包含其后代。默认门槛为 256 MiB 和账户保护量四分之一中的较小值。发信号前再次核验压力、归属、目标、进程出生时间和控制组，使用 pidfd 定向终止。临时限速最长约两秒，轮次、目标或压力改变时重新评估。禁止通过按用户名批量发信号替代此路径。

`memory_policy.account_fallback` 为布尔值，默认为 false。启用前说明风险并在隔离小池演练。仅 enforce 模式下，连续严重压力至少一秒、同一作业外目标保持首位、两次未找到足够大的进程组或精准处置后仍未明显缓解时，才考虑终止该用户作业外控制组内所有可核实的普通进程。要求匿名量超过保护量至少一个门槛，已核验进程的匿名常驻量合计至少覆盖匿名量一半且不低于门槛。单次精准处置后用量下降达到门槛时清零计数。同一账户兜底后至少冷却一分钟。压力缓解、目标切换、分配过渡、身份冲突或采样不全会阻止扩大范围。root、用户管理器、会话总线和内核 OOM 保护进程不作为目标。登录会话可能中断，用户服务可能自行重启。独立作业仍由调度器管理。

`events.json` 中 stop 记录范围（family、account、job）与数量，after 记录后续采样的剩余量和下降量，目标消失时为 null。同期程序仍可能分配或释放内存。关闭此功能时先将 account_fallback 设为 false 并重启监控。回退到不识别此字段的版本前从配置中移除该键。
