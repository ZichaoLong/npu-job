# NPU 作业调度管理

查看部署实际开放的账户、设备和活跃作业，用 `npu-job admin accounts`、`npu-job status` 与 `npu-job queue`。

所有账户省略 `--qos` 时都使用 `standard`。按 `priority` 提交的作业可以抢占 `standard` 作业。获准使用 `primary` 的账户还可选 `primary-wait` 等整组空卡，或选 `primary-preempt` 按规则抢占。授权档位、Linux SSH 权限和作业外设备 ACL 分别管理。

每个部署单独保存 profile、已装产品标签、发行包哈希、安装清单和验收记录。使用 `./npu-job-site inventory` 可对照发行包与现场。

## 按账户开放

```bash

npu-job admin status
npu-job admin audit
npu-job admin enroll USER --tier 2
npu-job admin preview USER
npu-job admin open USER
npu-job admin close USER
```

`enroll` 登记原档和共享关联，保留原来的开放状态。新登记默认为关闭。`--tier 3` 仅允许 `standard`，`--tier 2` 增加 `priority`，`--tier 1` 可用全部四个 QoS，且仅限部署清单 `owners` 中的账户。`open` 放行该账户的站点和原生提交入口，也使其新 SSH／编辑器终端显示队列提示。Linux 账户和 SSH 准入沿用原有管理流程。`close` 关闭新提交。已接收作业可从 preview 查看。

```bash
npu-job admin grant USER
npu-job admin preview USER
npu-job admin revoke USER
npu-job admin recall JOBID
```

`grant` 按账户临时开放全部四个 QoS，直到手动撤回。默认仍是 `standard`。撤回后，排队或以后重排时，超出授权的请求回到基础档位。节点已接受的本轮分配按获配时的 QoS 继续。只经站点批准、尚未获节点确认的请求，在撤权时重新裁决。需要当场收回时，对 preview 中选定的运行 JobID 执行 recall，沿用作业原硬截止及正常保存路径。脚本作业的累计用量保留。

## 交互准入与报表

每个 UID 的 `standard` 和 `priority` 作业合计最多有一份享受正式保障。其余可临时用卡，原有 32 份提交、8 份运行、4 份计时限额继续适用。`npu-job prefer JOBID` 更新本人下轮首选，按原作业余额恢复、按首选自己的队序正式获配。用 `npu-job queue --json` 查看每份作业的 `current_guarantee`、`prefer_next` 及属主的 `user_counts`。首选与作业在同一 SQLite 事务内持久化。

公开的四个 QoS 决定作业如何等待和抢占。提交钩子将新交互分配送到同一节点的隐藏交互分区，分区 QoS `npu-interactive-limit` 按 UID 限一份未结束交互。应用使用的 QoS 和跨档 32／8 限额沿用用户关联。进入已有分配的作业步复用原 JobID。

脚本作业让位在节点确认交互作业启动时登记。站点 SQLite 的 `interactive_preference` 事件列出实际被推迟的脚本作业及其属主 UID。启动中已预留的额度随决策持久保存。终端使用分配内的首个 Bash 提示符上报 `terminal_ready`，队列详情和管理报表读取同一状态。自定义交互命令没有标准 Bash 提示符时归入未观测。

`npu-job admin report --hours 24` 的 `experience` 按 QoS、申请卡数和指定 ID 分组。展示已走满 10 分钟观察窗的请求、及时可用终端数及比例、脚本作业首次正式获配等待的 P95、每次优先推迟的脚本作业与不同用户数。`loan_devices_hours` 按节点确认借卡至正式分配或释放的时间累加，跨报表边界只算重叠段。历史记录缺少节点时间的区间另列 `estimated_loan_device_hours`。快照估算是 `sampled_loan_device_hours`。待接单只占启动预留，报表在闲置原因中列为 `awaiting_node`。

## 保养和对账

```bash
npu-job admin pause
npu-job admin drain 6,7
npu-job admin audit
npu-job admin undrain 6,7
npu-job admin resume
systemctl is-active munge mariadb slurmdbd slurmctld slurmd npu-job-watchdog npu-job-scheduler npu-job-web npu-job-hardware.timer
sinfo -N -l
ss -ltn | grep -E ':681[789] '
journalctl -u npu-job-scheduler -u npu-job-watchdog -u slurmd --since '15 minutes ago'
```

pause 暂停新分配与新回收。drain 逐 ID 阻止新分配，已有实例保有其卡。暂停分配或标记设备维护会保留已发的保存截止。发起交接的人撤销请求时，控制器会重新判断是否仍须交卡。队列读同一快照，注意更新时间和暂停原因。audit 双向核对站点队列、原生待运行与运行记录、数组元素、启动计划及节点租约。两次独立新鲜快照均出现的差异列入 differences，瞬时差异列入 transient，快照过期时 status 为 stale。站点调度和 SlurmDBD 都在计算节点运行，三个 Slurm TCP 端口绑定 127.0.0.1，MariaDB 使用 Unix socket。

- 站点程序和示例在 `/usr/local/lib/npu-job-scheduler/`，Slurm 原生配置在 `/etc/slurm/`，固定版本前缀是 `/opt/npu-job-slurm/25.11.9/`。
- `/var/lib/npu-job-scheduler/private/jobs.sqlite` 的 state 是恢复点，event 按序记录申请、具体分配、通知、归还、重排及临时借卡转为正式分配。节点在 private/node 下保存按数值 JobID 和 generation 命名的计划、活动租约、截止和释放回执。同一回收事件重试沿用第一次截止。训练程序应能幂等处理保存通知。同一 JobID 可有多次持卡区间，用 `sacct -DX -j JOBID -o JobIDRaw,JobID,SLUID,User,State,Start,End,AllocTRES` 核对每轮的原生编号、属主、卡数和起止时间。站点按节点确认释放的时间结束本轮计费。
- 管理操作和结果记录在 private/admin.jsonl。实际入闸由 admission/user-UID 和 SlurmDBD 关联共同约束。udev 的附加 ACL 只授予无永久成员的 npu-job-device 组，Slurm 在已核准的任务凭据中追加它。正常会话沿用原 ACL。设备 cgroup 由 Slurm 管，shared 模式把任务的主存与 cpuset 并入站点原有开发大池。host 模式保留宿主对作业进程的 CPU、主存放置。
- Slurm 使用委托的 `slurmstepd.scope`，由内核的 cgroup BPF 限制作业设备。用 `systemctl show slurmd -p Slice -p Delegate` 和 `systemctl show slurmstepd.scope -p ControlGroup` 核对，另查实际作业的 `/proc/PID/cgroup`、可用 CPU 与设备打开结果。Prolog 记录每次原生分配的 SLUID，Epilog 用它匹配同一轮的退出。
- 计账或节点状态不明确时，新分配暂停。节点看门狗独立执行已签发的硬时限与保存截止。释放时须确认旧作业 cgroup 及驱动上下文已归还。若 Epilog 超时或节点重启留下旧租约，先比对对应 JobID、轮次、旧启动时间及驱动 PID 归属，再查 slurmd 日志。旧任务已确认结束时可用 root 执行 `/usr/bin/python3 -EsB /usr/local/lib/npu-job-scheduler/node.py verify NATIVE_JOBID UID GENERATION` 重做只读释放核验并登记回执。核验成功且原生 DRAIN 原因消除后再恢复相应节点。超长中断导致原生记录已清除时，优先保留原账本并联查 sacct。
- 调整排序系数或保障表在 policy.py 中进行。用同一组固定请求和 tests/policy_cases.py、tests/week.py、tests/audit_week.py 回归，在隔离集群复核后再替换线上版本。已发放的保障余额存于账本。

## 备份、恢复和回退

管理员可运行 `npu-job admin report --hours 24` 查看最近一天的实际等待、恢复、回填卡时、闲置原因和反复中断。分组使用档位、卡数和是否指定 ID。如设置了测试期截止，默认从该时刻之后计算。加 `--include-tests` 可查包含测试的时段。`save_notices` 统计保存通知，`interruptions` 统计回收期间实际交还的持卡段。已撤回且作业继续的通知只计入前一项。报表单列缺少现场观察的时长，旧历史缺失的留位原因无法补算。

日常 `npu-job admin backup /var/backups/npu-job/自选新目录` 用 SQLite 在线备份和 MariaDB 一致性导出保存账本。需要可恢复整套控制器现场时，在队列和节点租约排空后执行下列命令。快照含原生控制器状态、账户关联、配置与站点账本，在系统盘上以 root 私有权限保存。

```bash
npu-job admin pause
npu-job admin backup --cold /var/backups/npu-job/自选新目录
npu-job admin resume
```

冷快照在复制原生作业状态前短暂停止 slurmctld，使最后的 JobID 和终态落盘，再启动原控制器。恢复一个已排空的冷快照时，先保留需要的现状，停止这组调度服务，保留 MariaDB 和 MUNGE，按下列顺序操作。

```bash
systemctl stop npu-job-scheduler slurmd slurmctld slurmdbd npu-job-watchdog
npu-job admin restore /var/backups/npu-job/待恢复目录
systemctl start slurmdbd npu-job-watchdog slurmctld slurmd npu-job-scheduler
npu-job admin audit
npu-job admin resume
```

## 从 1.1.4 迁移到统一层级

2.0.0 更换原生 RPM、任务插件和进程归属检查。先保存发行目录、安装收据、队列及计账冷备、原有设备 ACL、PAM、服务覆盖和启动配置。准备独立管理入口，保留能启动旧内核参数和旧主机配置的恢复方案。迁移工具只管理产品文件、原生 RPM 和提交开关。主机启动项、开发池、登录配置和重启由站点管理员安排。

在已核验的新版发行目录执行。排空全队列及节点租约，确认可中断其他主机负载。维护期间保持 MUNGE 和 MariaDB 可用。

```bash
./npu-job-site migrate-v2 lock
systemctl stop npu-job-hardware.timer npu-job-hardware.service npu-job-web npu-job-scheduler
systemctl stop slurmd
systemctl stop slurmctld npu-job-watchdog
systemctl stop slurmdbd
./npu-job-site migrate-v2 apply
```

`apply` 会校验已登记文件和 RPM，保留数据库、账户、作业记录和原文件回退收据。切换到[统一层级和主机配置](host.md)后重启。先用独立管理会话核对资源池、作业服务、设备 ACL、历史作业及账户，再执行 `./npu-job-site verify` 和 `./npu-job-site migrate-v2 unlock`。完成[设备验收](verification.md)以后再恢复普通使用。

如需回退，保留维护标记或重新执行 lock，按相同顺序停止服务。以新版本工具执行 `./npu-job-site migrate-v2 restore --previous /path/to/1.1.4`，还原主机配置和旧启动参数，重启后用旧版 verify 校验，再用新版 `./npu-job-site migrate-v2 unlock --previous /path/to/1.1.4` 解除维护。若切换途中断，先核对收据和当前 RPM，使用同一发行目录继续 apply 或 restore。检测到未登记改动时应查明差异。

## 安装、验收及退出

从已核验的发行目录运行 `./npu-job-site preflight --profile PROFILE`、`install --profile PROFILE`、`verify`。完整退役时先排空队列和节点租约，再在已装发行目录执行 `./npu-job-site remove`。它核对所有权、保存冷备份、恢复原设备 ACL，并撤下产品服务和原生 Slurm RPM。安装被中断时可以重试同一条命令或使用 `rollback`。卸载输出会给出备份目录。 [主机设置](host.md) · [设备验收](verification.md#设备验收)
