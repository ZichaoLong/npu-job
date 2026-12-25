# NPU Job 安装与退役

发行包包含调度策略、用户命令、网页、守护进程、打过补丁的 Slurm RPM 及其公开上游源码。当前计算后端适配 HCE 2.0 aarch64、Python 3.9+、systemd、统一 cgroup v2 及内核 cgroup 设备 BPF 和 CANN 驱动。原生控制器逐次检查分配授权，原生任务插件把分配落实到设备权限。直接安装上游原版 Slurm 缺少这两项集成。

## 计算后端

1. 在管理员保管的目录核对发行归档的 SHA-256。在解包目录运行 `sha256sum -c SHA256SUMS --quiet`。按 `manuals/host.md` 准备驱动、设备 ACL、MUNGE 和 MariaDB。
2. 复制 `profiles/standalone.json` 为部署清单。填写 `hostname -s`、集群名、设备数、处理器拓扑和 RealMemory（MiB）。`owners` 列出长期获准使用 `primary-wait` 和 `primary-preempt` 的账户，`direct_owners` 保持空数组。设备数需与驱动及设备文件一致。
3. 选择 CPU 与主存模式。`host` 使用 system.slice。`shared` 把作业和开发会话放到预设的共享池中，需先配置开发组、cpuset 和内存上限。两种模式按同一套规则分配设备。
4. 从解包目录执行下列命令。安装器检查前提、安装原生 RPM、登记账户和 QoS、写配置并启动服务。确认运行状态后，按账户开放提交。

```bash
./npu-job-site preflight --profile /root/npu-job-profile.json
./npu-job-site install --profile /root/npu-job-profile.json
./npu-job-site verify
npu-job admin enroll USER --tier 2
npu-job admin open USER
npu-job queue
```

原生程序位于 `/opt/npu-job-slurm/25.11.9/`，Slurm 配置位于 `/etc/slurm/`，产品程序位于 `/usr/local/lib/npu-job-scheduler/`，部署参数位于 `/etc/npu-job/site.json`。安装器用 `slurmd -C` 复查 CPU 和内存。新部署须为独立的计算后端提供未占用的 Slurm 配置、状态目录、服务名及数据库。

## 登录前端和网页

同一台计算服务器即可提交和查看作业。需要独立前端时，使用 `profiles/login.json` 配置同一集群和设备数，`control_ssh` 填用户能解析并认证的后端 SSH 别名，`snapshot_url` 填可达的后端网页地址。前端按本人身份转发命令，作业目录应在后端的同一路径可访问。上游快照与前端网页应使用不同端点。填写前端 profile 后，使用相同的 preflight、install、verify 流程。多计算节点的架构和验证条件见 `manuals/multinode.md`。

网页默认监听 `127.0.0.1:8788`。从工作站运行以下命令，打开 `http://127.0.0.1:8788/guide.html`。

```text
ssh -N -L 127.0.0.1:8788:127.0.0.1:8788 <user>@<ip>
```

`/api/queue` 与 `/api/status` 提供公开快照。打开 `/index.html` 可查看作业和 NPU 详情。开启镜像作业的站点另有 `/images.html`。内置调度说明在 `/rules.html`。安装后可通过 `./npu-job-site configure-web --bind 127.0.0.1 --port 8788` 更改监听。使用域名时由站点反向代理配置 TLS、认证和可见范围。`host/login/npu-job-notice.sh` 可供 SSH 和编辑器终端共用。

## 核验、回退与卸载

`./npu-job-site inventory` 读取私有安装清单，列出角色、profile、文件摘要或链接目标。相同版本、相同 profile 重复安装会核验登记状态。中途失败时修复前提后重复 install，或从同一发行目录运行 `./npu-job-site rollback`。从 1.1.4 迁移计算后端时按 `manuals/admin.md` 的离线流程切换原生包和主机配置。从 2.0.0 或 2.1.0 升级，两种角色均可在排空后使用 `update-policy` 和 `update-policy --revert`。从 2.6.0 升级到 2.7.1 前排空队列，安装器会重启调度、看门狗与网页。从 2.7.0 更新只涉及客户端和随包资料。升级保留原作业历史。只有单独执行管理员归零操作才会清空在线账本。独立管理的主存监控按主机手册单独升级。可选镜像运行时、按账户回收、站点标题、额外网页和资源看板见 `manuals/admin.md`。两端都需核对版本与集群配置。

完整退役时先排空等待、运行和恢复队列。在已装发行目录执行以下命令。

```bash
./npu-job-site verify
./npu-job-site remove
```

安装器确认队列和租约均为空，关闭提交，存档 SQLite、Slurm 状态、配置、设备 ACL 和专用 MariaDB 数据，再撤下产品服务、文件和原生 Slurm RPM，恢复最近确认的主机基线 ACL。记录在 `/var/backups/npu-job/`，中断后可重试同一 remove。MUNGE、MariaDB 主服务、厂商驱动和选配的主机资源池由各自的管理员维护。恢复冷备份需匹配版本以及 UID/GID，详见 `manuals/admin.md`。

只演练文件布局时，用 `./npu-job-site --root 临时目录 install --profile PROFILE`，再用同一 root 运行 verify、remove。真实服务与设备授权由 `qualification/live-role.sh` 和目标设备验收覆盖。

安装后调整直用名单使用 `npu-job admin access` 和 `npu-job admin direct`，操作、预览与中断恢复见 `manuals/admin.md`。部署清单和主机 udev 基线由管理员保留。
