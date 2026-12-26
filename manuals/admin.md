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

策略 1.1.0 起，`primary-wait` 和 `primary-preempt` 的交互作业可以省略 `--time` 不限时运行，也可指定时限。`standard` 和 `priority` 的交互默认及最长 60 分钟。CLI 拒绝超长请求，原生提交钩子按实际分区类型和 QoS 限定预算。作业开始前降档会收紧超出的交互时限。`npu-job policy --json` 的 `rules.interactive_seconds_by_qos` 按 QoS 给出上限秒数，`null` 表示无上限。旧客户端仍能读取 `interactive_seconds` 作为普通交互上限。进程持卡由节点看门狗按秒执行，Slurm 的分钟时限留有收尾余量。

每个 UID 的 `standard` 和 `priority` 作业合计最多有一份享受正式保障。其余可临时用卡，原有 32 份提交、8 份运行、4 份计时限额继续适用。`npu-job prefer JOBID` 更新本人下轮首选，按原作业余额恢复、按首选自己的队序正式获配。用 `npu-job queue --json` 查看每份作业的 `current_guarantee`、`prefer_next` 及属主的 `user_counts`。首选与作业在同一 SQLite 事务内持久化。

公开的四个 QoS 决定作业如何等待和抢占。提交钩子将新交互分配送到同一节点的隐藏交互分区，分区 QoS `npu-interactive-limit` 按 UID 限一份未结束交互。应用使用的 QoS 和跨档 32／8 限额沿用用户关联。进入已有分配的作业步复用原 JobID。

脚本作业让位在节点确认交互作业启动时登记。站点 SQLite 的 `interactive_preference` 事件列出实际被推迟的脚本作业及其属主 UID。启动中已预留的额度随决策持久保存。终端使用分配内的首个 Bash 提示符上报 `terminal_ready`，队列详情和管理报表读取同一状态。自定义交互命令没有标准 Bash 提示符时归入未观测。

`npu-job admin report --hours 24` 的 `experience` 按 QoS、申请卡数和指定 ID 分组。展示已走满 10 分钟观察窗的请求、及时可用终端数及比例、脚本作业首次正式获配等待的 P95、每次优先推迟的脚本作业与不同用户数。`loan_devices_hours` 按节点确认借卡至正式分配或释放的时间累加，跨报表边界只算重叠段。历史记录缺少节点时间的区间另列 `estimated_loan_device_hours`。快照估算是 `sampled_loan_device_hours`。待接单只占启动预留，报表在闲置原因中列为 `awaiting_node`。

## 设备访问与释放

运行 `npu-job admin device-health` 分开查看每个逻辑 Device 的队列、节点租约、UDA 共享标记与最近一次硬件采样。此命令只读，不调用 NPU 运行时。`usable` 始终为 `null`，应用能否使用还需在授权作业步验证。先检查 `queue_stale`、`hardware_stale`，过期或不可得的采样不计作空闲。管理报告可能含用户和驱动命名空间编号，限管理员使用。命名空间计数、HBM 基线和空的进程表都不足以证明可打开设备。

对于要求多个执行环境共用同一分配的 CANN 站点，可在暂停分配并排空时运行 `npu-job admin sharing-check on`。它只设置本站检查，保存在后端 `private/control.json`，默认关闭。不会修改驱动。启用前确认 `/proc/uda/udevice` 中每个就绪的本地实体都有可解析的共享标记，包括空闲设备。核对 `device-health`、`admin audit` 和 `queue --json` 后再恢复分配。若配置或驱动版本无法提供这些字段，请先验证适配方式。

模式切换的 --require-shared 和每次分配的 sharing-check 各自独立。admin access 的 require_shared 和 allocation_requires_shared 分别报告两者。需要持续保护时，分别核对切换和发放两层，不能从其中一项推断另一项。

开启后，调度器暂时排除无法确认共享的 Device，节点在接单前再次核验。队列的 `sharing_blocks` 按 Device 标记原因。故障消失后自动恢复候选，人工 `drain` 仍然有效，已有作业不因此被终止。最后一次核验后驱动仍可能变化。更改驱动前必须进入维护窗口。关闭检查需先暂停并执行 `npu-job admin sharing-check off`。回退到不识别该检查的版本时，保持外部维护限制，逐项核对驱动配置。

交还时若 `release_blocker` 是 `tasks_remaining`，检查该步残留任务。`driver_process` 表示目标设备上仍有未排除的驱动进程，`cgroup_unverified` 或 `driver_unverified` 表示无法核实。节点在有限时间内重试，复查用户进程树后才写交还回执。若交还回执已持久化且进程在移除活动租约前中断，重试时逐字段比对原租约，完全一致才完成清理。核验不通过时保留租约，Slurm 也可能排空整个节点。不要仅凭采样清除租约、恢复节点或重置驱动。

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

普通在线备份即使恰逢控制器停止也不能用于完整恢复。冷备先检查全队列、冻结时间、授权、票据及 DBD 待写消息。保存 snapshot_sha256 到受保护的独立记录。摘要必须来自可信源。调度模式的冷备可同批次恢复，只有 --portable 备份可用于替换机。旧版迁移备份只交对应版本的专项恢复流程。冷快照在复制原生作业状态前短暂停止 slurmctld，使最后的 JobID 和终态落盘，再启动原控制器。恢复一个已排空的冷快照时，先保留需要的现状，停止这组调度服务，保留 MariaDB 和 MUNGE，按下列顺序操作。

```bash
systemctl stop npu-job-scheduler slurmd slurmctld slurmdbd npu-job-watchdog
npu-job admin restore "$DIR"
# 在核对目标批次、冷备摘要、原件备份和预览结果后单独执行
npu-job admin restore "$DIR" --snapshot "$SHA256" --target-epoch "$EPOCH" --apply
systemctl start slurmdbd npu-job-watchdog slurmctld slurmd npu-job-scheduler
npu-job admin audit
```

同批次预览核对身份、配置、准入、账本事件前缀、原生序号、作业数量及作业和作业步表校验值。按主键顺序逐行核对，忽略控制器重启会刷新的作业表 mod_time。校验期间临时文件按较大表每行约 65 字节预留。目标的两张表都为空时允许恢复，仍有记录时必须完整匹配。若只剩部分记录，先保全现场，在隔离副本核对差异。已有维护门、活动授权、更新的目标作业历史或不确定状态阻止恢复。调度器即使冻结也会定期写入观测。若现场账本完整包含备份历史，且仅多出全部设备均为暂停或停发、无作业和预留的观测，则原样保留现场 SQLite 账本及 WAL。预览和执行结果的 retained_observations 显示保留条数与摘要，为空表示使用快照账本。预览不能证明外部状态一致，执行前保全完整目标。执行会写入独立维护门及 private/replacement.pending，保留主机权限、本机准入、当前停发设备清单和共享检查设置。导入后复核 SQLite、原生记录数、两张表的校验值、冻结和维护门。失败或中断保持停服，核对原现场及回退点，禁止直接删除 pending 或重复导入。成功后仍暂停。管理员分别核对原生记账、权限、服务和当前批次，确认 pending 已消失且门内容恰为本次 offline replacement 加对应摘要后，才可单独撤门并恢复发放。

## 替换已隔离的单机控制器

仅用于同版本、同配置、相同账户身份的独立后端。硬件和站点拓扑由管理员另行核对，程序检查已配置的站点参数与 Slurm 文件。普通恢复仍要求同一 epoch，跨机器不要复制原生在线数据库文件。

### 原机准备

1. 协调停写，停止新的提交来源，确认调度模式、设备直用权限已撤回，队列和租约排空。仅暂停调度不能阻止新提交。备份期间独立维护门与临时门要分清归属。
2. 管理员执行 `npu-job admin pause` 后，在新目录执行 `npu-job admin backup --cold --portable DIR`，等候冷备返回。用独立可信渠道保管 `replacement_sha256`。冷备暂时停止并重新启动原控制器。切换前另行隔离原机，确保原机不再写入或对外提供作业入口。不能让两个控制器使用同一批次。
3. 安全转运整个目录，保留数字属主、权限和内容。快照含账户、作业历史、计费与配置等私密内容。摘要可检验内容，不能代替来源鉴别。只接受可信管理员制作并受保护的快照。备份时仍有作业、外部写入或存在未知数据库对象时不可作为接管依据。

### 空白替换机

使用相同发行、Slurm 和站点配置全新安装。复原相同 UID、名称、主组、Slurm 服务身份和登记集合，并核对主机与存储。准备同样的独立计费库。隔离所有用户入口，防止试作业写入目标历史。暂停后按前节停止五项服务，保留 MariaDB 和 MUNGE。检查没有已有的维护、重置或授权事务。新目标必须有自己独立的空批次。

```bash
npu-job admin restore "$DIR" --replacement "$SHA256"
```

预览成功后确认返回的源 epoch 和目标 target_epoch。程序核对目录摘要、身份、配置、版本、数据库结构、控制器序号、授权和账本。只有接受整机替换且原机确已隔离，才能用预览中的目标批次执行下列命令。

```bash
npu-job admin restore "$DIR" --replacement "$SHA256" --target-epoch "$TARGET_EPOCH" --source-offline --apply
```

恢复采用原批次、原控制器状态、原计费、队列历史和账户准入。新机保留自己的节点和设备基线，不继承直用名单及租约。替换目标若有准入票据、作业或作业步历史会拒绝接管。两端停发设备取并集，两项共享检查分别沿用两端中更严格的设置。核查后方可单独放宽。跨数据库和文件系统的替换无法整体原子提交。执行期间会写 `private/replacement.pending` 和持久维护门。失败或断电后隔离目标，保留故障证据并重新建立空目标。不要直接删除 pending 或继续放行。

成功后仍冻结且保留维护门。按前节启动服务，核对 epoch、账户、序号、历史、设备、提交阻断、队列和审计。确认 pending 不存在、维护门路径与返回值一致、属主与模式正确，且内容严格等于 `offline replacement: ` 加本次摘要和一个换行。仅在原机仍隔离、检查通过且确认接管时移除本次创建的门，再单独执行 `npu-job admin resume`。出现其他维护门或检查失败时保持隔离。首次接受新写入后不能直接回切旧快照。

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

从已核验的发行目录运行 `./npu-job-site preflight --profile PROFILE`、`install --profile PROFILE`、`verify`。完整退役时先排空队列和节点租约，再在已装发行目录执行 `./npu-job-site remove`。它核对所有权、保存冷备份、恢复已登记的主机设备 ACL，并撤下产品服务和原生 Slurm RPM。安装被中断时可以重试同一条命令或使用 `rollback`。卸载输出会给出备份目录。 [主机设置](host.md) · [设备验收](verification.md#设备验收)

## 从 2.1.1 至 2.7.1 更新

先在已部署发行目录执行 `./npu-job-site verify`，备份安装清单和站点自有页面、配置。使用 2.8.0 解包目录完成更新。

```bash
./npu-job-site update-policy
./npu-job-site verify
```

先暂停分配并排空队列。若有旧直用规则，按下文提前迁移。安装器在维护期间暂时关闭提交，重启调度器、看门狗与网页。从 2.7.1 更新到 2.8.0 涉及提交钩子、策略 1.1.0 和设备核验，需排空并重载 Slurm 配置，原生 RPM 保持原版本。独立管理的开发池及站点采样服务按[主机说明](host.md)同步更新。升级后检查网页、npu-job admin audit 与定时器。

升级和归零分开执行。完成归零后，旧版无法识别当前批次的容器索引，不要直接降级后放行。仍在原批次时，回退前先还原站点配置与配套采样服务，在 2.8.0 目录执行 `./npu-job-site update-policy --revert`，使用原发行目录运行 `verify`。新版静态页和可选资源服务由站点单独管理，回退前保留备份。

## 从 2.0.0 或 2.1.0 更新

两个角色均保留原生 RPM 和调度账本。先核对旧版 `verify` 和系统配置，排空队列，暂停分配并做冷备。在新发行目录运行 `./npu-job-site update-policy` 和 `./npu-job-site verify`，再核对 `npu-job admin audit` 和网页，恢复分配。若需回退，先排空队列并停用额外的容器清理计时器。在同一新版发行目录执行 `./npu-job-site update-policy --revert`，使用旧版 `verify` 复核。回退不删除个人镜像、额外网页、容器和运行时配置。管理这些站点自有文件时须单独备份。

## 选配镜像作业

先验证普通账户在作业内外可访问同一个本地 Rootless Podman 库，设置 subuid/subgid、用户运行目录和储存配额。需要支持保留附加组的 crun，先在无直用授权的用户下验证作业外、不同分配之间的设备访问。建议由管理员维护只读的分版本公共镜像库，使用 `additionalimagestores`。已有派生镜像仍可能引用旧层，先检查引用再退役。

在计算后端安装仅管理员可改的 `/etc/npu-job/containers.json`。未安装时可照常使用无镜像作业。以下路径是示例，驱动目录按相同路径只读绑定。

```json
{"podman":"/usr/bin/podman","driver_paths":["/usr/local/Ascend/driver"],"shm_size":"4g"}
```

容器沿用作业的 cgroup、附加组和宿主网络。只传入获配的设备、驱动控制节点和明确的绑定。宿主回环服务对容器可见。同账户仍能在作业外管理自己的容器，禁止普通用户访问特权引擎。`/run/npu-job/allocation.json` 只读提供 `job`、`generation`、`attempt` 和宿主 `devices`，程序使用框架返回的本地序号。作业号、设备列表和宿主代理变量不额外写入镜像环境。默认不创建镜像声明的匿名卷。镜像需提供所用命令，交互默认需要 Bash。

每次启动以个人身份登记在 `~/.local/state/npu-job/containers`，私有镜像暂用 `localhost/npu-job-pin` 下的独立标签保护。请勿在作业存续期间强制删除镜像、清空镜像库、手动重启或改名受管容器。失败时先看 `npu-job show JOBID`、`podman ps -a` 和容器日志。`--keep` 不承诺突然断电后能找回所有修改。`show` 建议的 `commit --config` 复用原工作目录，未指定时恢复到 `/`。原镜像既无 ENTRYPOINT 又无 CMD 时，使用 `/bin/bash` 作为默认命令，避免保留调试命令。Podman 合并元数据时可能添加 `container` 和 `TERM`。发布前检查依赖、镜像配置和文件。

站点启用镜像时，将 `host/containers/` 的配套单元安装到 `/etc/systemd/user/`，为开发账户启用用户管理器与 linger，以各账户身份执行下列命令。停用时先完成回收，再 `disable --now` 该计时器。不要从 root 的计时器运行个人引擎。

```bash
systemctl --user daemon-reload
systemctl --user enable --now npu-job-containers.timer
journalctl --user -u npu-job-containers.service
```

正常退出由 Podman 移除临时容器。强制退出后，计时器交叉核对新鲜队列、Slurm、授权、作业 cgroup、容器 ID 和进程。遇到身份不符、PID 仍在使用或状态不明时保留现场。保留的容器不会被强制删除。个人引擎报错时检查项目配额、临时空间和用户服务日志。

## 网页与站点指南

内置页面各有独立地址。`/index.html` 显示集群概览，`/guide.html` 是作业手册，`/images.html` 是可选的镜像手册，`/rules.html` 解释 NPU 作业调度。默认根地址打开概览。原 `/#guide` 链接仍可打开手册。点击导航回到相应页面顶部，章节链接定位到指定小节。

按需创建 `/etc/npu-job/portal.json`。下例使用自定义标题，允许扩展页指向指定的 HTTPS 主机。

```json
{"title":"开发服务器","links":["docs.example.org"]}
```

未设置标题时显示“NPU 作业”。默认按 `/etc/npu-job/containers.json` 是否存在显示镜像手册。独立登录前端可设 `"images":true`。此项仅控制手册显示。`links` 只接受精确的主机名，默认不允许外链。`resources` 用于下文的可选统计。

管理员可以把静态 HTML 片段放在独立目录的 `index.html`，在 `/etc/npu-job/web.d/` 下为每页建立一个 JSON 文件。下例让指南排在第一位，根地址仍先看概览。

```json
{"title":"本站指南","path":"/site/","directory":"/usr/local/share/site-guide","position":0,"homepage":false}
```

`position` 取 0 到 4，依次插入概览前、作业手册前、镜像手册前、调度规则前、调度规则后。隐藏镜像手册时仍保留这个排序位置。同一位置按配置文件名排序。最多一页可设 `homepage` 为 true。路径只允许小写字母开头的单段字母、数字和短横线。全部文件和路径组件须 root 所有、其他人不可写，禁止符号链接。页面和配置各限 512 KiB，网页服务需能读取。

只提供正文，例如 `<h1>本站指南</h1><article><h2>入门</h2><p>先看 <a href="/guide.html">作业手册</a>。</p></article>`。可用标题、列表、表格、代码和链接。`<pre><code>` 自动带复制按钮。支持本页锚点、已注册的站内路径和经允许的 HTTPS 主机路径。仅接受有限的 HTML 标签以及 id、class 和受限 href。网页不执行扩展脚本，也不提供目录浏览。配置有误时跳过该页，检查服务日志。页面对能访问本站网页的所有人可见，禁止放入账户秘密。修改以上内容后重启 `npu-job-web.service`。

## NPU 详情

计算后端的 `npu-job-hardware.timer` 在每次采样结束约 30 秒后再次启动。网页浏览和命令行查询都复用 `/run/npu-job-scheduler/hardware.json`，重启机器后重新积累。`npu-smi` 提供物理编号、AICore、HBM 和活跃进程。CANN 后端从 `/usr/local/dcmi/libdcmi.so` 读取 NPUUtil、AIVector、AICPU，并由逻辑 ID 映射到同一套物理编号。某个来源失败时保留该来源上次成功的值和时间。查看过期标记和服务日志，缺样不能推断空闲。

`/api/status` 的 `hardware` 记录这四项利用率最近一小时的点和最近 2 分钟、8 分钟、1 小时的有效样本算术平均。左开右闭，窗口未满、存在空值或间隔超过 45 秒时标星。HBM 仅展示最近一次有效驱动采样。实际使用者来自驱动活跃进程的有效 UID，可明确归属的 `/etc/subuid` 映射合并到对应账户。查不到、身份变化或有歧义时显示未知。按账户给出每个设备的进程数和最长进程时长，不发布 PID 和命令行。调度分配以队列为准，进程启动和采样之间可能有延迟。

网页进程只缓存最近一份解析后的硬件数据，按设备号、文件编号、修改时间和大小识别原子替换。每次请求都重新读取队列并判断时效。队列超过 8 秒、硬件快照超过 65 秒或时间在未来均标为过期。作业与设备详情可复用同一份状态。

## 可选站点资源统计

设置 `"resources":"/run/site-resources.sock"` 后，集群概览增加账户资源、存储和网络。发布者由站点维护。默认关闭，网页服务以非特权账户运行，只向固定路径的 root 所有的 Unix 流套接字建立连接，核对对端 UID 为 0。每个连接只读一行不超过 1 MiB 的 UTF-8 JSON，超时 1.5 秒，不发送查询参数。建议单独提供只含公开汇总的套接字，并检查网页和本地套接字各自的可见范围。不能把私有运维接口直接接到这里。

```json
{"version":1,"at":1800000000,"accounts":[{"name":"example","active":true,"cpu":2.5,"memory":4.0,"devices":[0],"read":1.2,"write":0.0,"project":5,"soft":10,"hard":15,"deadline":0,"scratch":1,"limit":4,"nfs":2,"ext_rx":1,"ext_tx":0,"int_rx":0,"int_tx":0}],"nic":[1.2,0.2],"volumes":[{"name":"Data","free":250,"total":500}],"times":{"memory":1800000000,"io":1800000000,"net":1800000000,"project":1800000000,"scratch":1800000000,"nfs":1800000000},"stale":[]}
```

- `at`、`times` 和 `deadline` 使用 Unix 秒，`deadline` 为 0 表示没有进行中的宽限期。`stale` 列出失效的来源名称，取值与 `times` 的键相同。首轮采样可返回 `{"version":1,"pending":true}`，HTTP 层以 202 响应。
- CPU 按逻辑核，内存按 PSS，容量用 GiB，I/O 和网络用 MB/s，`nic` 为整机接收和发送。`devices` 使用物理编号数组。`ext` 和 `int` 分别代表公网和内网，`rx` 和 `tx` 分别代表接收和发送。
- `project` 为个人已用量，`soft` 和 `hard` 是两种限额，均为 0 表示没有限额。`scratch` 和 `limit` 表示临时已用和上限。缺失值用 `null`，避免将未知用量记为 0。
- 账户的 `active` 由发布者根据实际用量判断，可在顶层给出 `active_window_seconds` 说明回看秒数。可选的 `quota_state` 支持 `normal`、`unlimited`、`near`、`soft`、`expired`、`hard`、`unset`、`unknown`，`scratch_warning` 为布尔值。缺少这些字段时，网页按上限、用量和期限估算提醒。全站配额提醒按账户去重，独立于搜索和活跃筛选。
- `times` 可包含 `cpu`、`memory`、`io`、`net`、`devices`、`project`、`scratch`、`nfs`。以这些名称列出首次采样中的 `pending_sources`、失效的 `stale` 和统计不完整的 `partial`。单个账户也可以提供 `partial`。`~` 表示旧值，`*` 表示只统计到部分数据。整体快照超过 10 秒或时间在未来时标旧。
- 资源标签可见时，网页约每 2.5 秒请求一次 `/api/resources`，三个面板复用同一份快照。服务端在内存合并一秒内的重复请求，202 只保留 150 毫秒，浏览器约 350 毫秒后重试。发布者离线时显示提示，队列和设备仍可独立查看。取消 `resources` 设置并重启网页后即可移除这三个面板。

### 可选的资源列

在 `portal.json` 登记要展示的数值列。以下配置将线程放在 CPU 用量下方，将缓存放在存储页，并在账户缓存使用率达到 85% 时提醒。

```json
{
  "resources":"/run/site-resources.sock",
  "resource_columns":[
    {"key":"tasks","slot":"cpu","label":"线程","source":"threads","pool":true,"hint":"登录和用户服务合计"},
    {"key":"cache","slot":"storage","label":"缓存","unit":"MiB","scale":1024,"precision":1,"warn":0.85}
  ]
}
```

发布者在每个账户中发送 `"extras":{"tasks":[5,1000],"cache":[0.25,1]}`。两个数依次表示已用和上限。上限必须为正数。仅在 `extras` 内读取声明的键。标签、提示和单位由管理员配置，快照中的文字不会成为列标题。重启网页生效。缺值显示「—」，排序时排在已知值之后。

- 最多八列。每列须有独立的 `key`（小写字母开头，随后可用小写字母、数字和下划线，总长不超过 31）、`slot`、`label`。最多一列用 `cpu`，其余用 `storage`。标签、单位、提示最长分别为 20、12、128 个可打印字符。
- `scale` 是显示倍率，默认为 1。`precision` 为 0–3 位小数，默认 0。`warn` 为大于 0 且不超过 1 的比例，默认关闭。`pool:true` 额外显示顶层 `pool.extras` 中同名的已用和上限。
- `source` 默认沿用 `scratch`，线程用 `threads`。发布者在顶层传 `"extra_sources":{"threads":{"at":1700000000,"partial":false},"guard":null}`。分别记录线程、主存保障采样。与快照时间相比早超过 10 秒或晚超过 1 秒的来源不可用，缺失时主动传 null。来源相互独立。
- 可选的 `pool` 主存字段为 `used`、`hard`、`pressure`（normal、pressure、critical）、`mode`（off、observe、enforce）。各账户可发 `protected_gib`、`resident_gib`、`extra_gib`，依次为保障、内核计费估算和正超额合计，单位 GiB。进程 PSS 单独显示。勿向公开套接字发布私有记录。

### 可选的账户显示名

在 `portal.json` 中给 `display_name_label` 设置列标题，并让发布者在每个账户中按需提供 `display_name`。例如，以下配置可将 `{"name":"alice","display_name":"研究组"}` 中的「研究组」显示在账户旁。

```json
{"resources":"/run/site-resources.sock","display_name_label":"团队"}
```

列标题为 1–24 个可打印字符。显示名允许 1–64 个可打印字符，缺失或格式无效时显示「—」。账户资源在窄屏上将显示名放在登录名下方。账户资源、存储和网络均可按登录名或显示名搜索。作业与设备仍使用登录名。

默认不设置列标题，网页和 `/api/resources` 均不提供显示名。启用后所有能访问网页接口的人均可读取，站点应仅提供允许公开的文本。配置变更后重启网页服务。发布者及其套接字有独立的访问范围，撤下显示名时也应在发布端停止发送该字段。

## 变更作业外设备直用权限

全站只有一种设备使用模式。初装为 `scheduled`，普通账户只能随作业获配。切到 `direct` 后 Slurm 保持运行，提交、分配和节点接单均关闭。直用账户可以访问整机设备，自行协调使用。驱动共享、设备授权和调度 QoS 分别管理。切换不会改变账户档位、提交开关、历史记录或驱动设置。

先安排静默窗口，排空作业和驱动进程，禁止并行变更身份和设备。root 在计算后端运行以下命令。全站切换须核对预览中的用户名、UID、当前与目标权限，使用本次预览的确认码。

```sh
npu-job admin access
npu-job admin pause
npu-job admin access direct --dry-run
npu-job admin access direct --confirm TOKEN
npu-job admin direct grant USER --dry-run
npu-job admin direct grant USER
npu-job admin direct
npu-job admin direct revoke USER
npu-job admin access scheduled --dry-run
npu-job admin access scheduled --confirm TOKEN
npu-job admin audit
npu-job admin resume
```

- 首次启用前确认主机驱动适配、设备节点和 udev 冷启动权限。需核验全部设备共享的部署在预览和执行时均加 `--require-shared`。此要求会持久保存，检查失败时禁止新授权和恢复发放。命令不会修改驱动。
- 直用名单保存在计算节点的私有状态中，切回调度时撤掉节点上的个人 ACL，保留名单供下次复核。调度模式允许从名单移除账户。删除、停用或复用 UID 前先撤权。设备重建、重启后保持冷启动权限，核对账户与驱动后重新预览和确认 `access direct`。勿把个人 ACL 写入 udev。
- `roster` 为保留名单，`applied` 为上次完成的写入，`actual_uids` 为逐节点实测。遇到 `healthy=false` 查 `problems`。设备忙时先等程序和容器自行结束。撤权后等待下一次驱动采样。ACL 不会强制关闭已有句柄。站点仍需验证进程和容器清理、驱动释放与跨会话使用。
- 操作中断时先查看 `admin access`，暂停其他维护。确认全部直用任务结束后预览 `npu-job admin access recover --dry-run`，复核并用 `--confirm TOKEN` 执行。恢复会清除已知个人权限、保持停发，未完成的新增不会自动获得授权。未知 ACL、身份变更和外部维护门须独立核查。
- 回退、归零和卸载在调度模式下进行，先排空并暂停。恢复冷备使用同一批次、无维护门的调度快照。单独备份私有访问记录和设备基线，禁止将旧主机的直用权限直接恢复到新主机。

### 迁移已有直用名单

2.7.1 单机后端已使用旧直用规则时，先保留受保护的独立维护门及其原始副本、已安装清单、部署 profile、设备 ACL、规则、账户与冷备。确认暂停且所有工作负载退出。在维护窗口中使用已校验的新发行目录执行 `/usr/bin/python3 -EsB source/admin.py backup --cold --keep-maintenance /root/gate.copy /root/new-cold-backup` 可在升级前保留外部维护门完成冷备。此步骤会停启控制器，旧版备份用对应版本恢复。旧配置的用户必须全部匹配。仅对逐节点确认的额外授权逐个传 `--adopt USER`，不改动其 QoS。预览仅核对配置，实际执行还需设备空闲。

```sh
./npu-job-site prepare-access --profile /root/site.json --rule /etc/udev/rules.d/99-zz-host.rules --keep-maintenance /root/gate.copy --dry-run
```

核对后将 `--dry-run` 换为 `--confirm TOKEN`，中断时使用同一组参数复核并续做。操作会将主机基线和 profile 的 `direct_owners` 清空，保留待确认的名单。随后执行 `./npu-job-site update-policy --keep-maintenance /root/gate.copy`。回退加 `--revert`，保持冷启动基线。需恢复直用时，在新版本上用 `admin access direct` 预览及确认时均加相同的 `--keep-maintenance`。原维护门仍由创建它的管理员核对和解除。任何一步都不得令旧调度器与直用权限同时生效。

## 看板首栏和详情

站点可在 `portal.json` 设置 `"accounts_first": true`，配置资源来源后默认进入账户资源。未提供资源服务时默认显示作业与设备。节点名默认隐藏，可用 `"show_node": true` 显示。容量记录可以附带布尔字段 `detail`，设为真时仅在详细指标或低余量时显示。扩展列的提醒在折叠时仍会计算。独立采样时间和正常诊断信息可按需查看。

作业主进程占用设备时，另一个终端运行 `npu-job devices` 可能收到设备忙的提示。此时仍显示调度分配的物理编号，跳过未经核实的运行时映射。若需核对应用内编号，在主进程初始化设备前运行该命令。

## 归零和恢复

供使用受管 Slurm 25.11.9 和独立 MariaDB 记账库的单机后端使用。登录前端无需执行。归零从 1 重新分配 JobID，清空在线作业及作业步、近期用量、排队和节点历史。账户、默认 QoS、临时授权、设备排空、主机策略、用户文件、容器和运维审计保留。安装、升级和服务重启不会触发归零。单个运行批次内暂不支持 Slurm 编号自动回绕。

先检查发行包和空队列，告知用户停止依赖旧编号的自动化操作。排空含暂停、重排、结束中和数组元素在内的全部作业。确认设备租约、作业 cgroup、会计消息、预留和验收票据均已清理。归零要求原生节点处于空闲可用状态。维护期间不要另外修改系统配置或直接操作原生调度器。

```bash
./npu-job-site verify
npu-job admin audit
npu-job admin reset
npu-job admin reset --apply TOKEN
```

预览只读取现场，用返回的 token 替换 TOKEN。状态变化后重新预览。执行时自动阻止提交、停止后端写入、制作并校验冷归档，在临时数据库完整恢复原始备份。新的空账本保留原始关联 ID、策略表及管理事务，逐表校验后在一个 InnoDB 事务中切换数据。文件与数据库分阶段提交，进度写入 private/reset.json。服务重启后核对账户、分区、队列、编号和账本，再恢复原准入。空白控制器可能保存序号 0，此时 Slurm 从 FirstJobId 1 发号。第一个实际提交可能消耗编号。

归档在 /var/backups/npu-job 下，限 root 读取，含敏感配置、原生状态、节点回执、记账 SQL、调度账本和离线报表。每次使用独立目录，保留并按站点策略备份。用 `npu-job admin reset --archives` 查看批次、维护阶段和归档 ID，用 `npu-job admin reset --check ID` 校验摘要并读取报表。常规冷备份只能恢复同批次的数据。不要将归零归档传给常规 restore。

### 保留维护窗口与故障恢复

- 在 `--apply TOKEN` 后加 `--hold` 可以在核验完成后继续禁提。使用 `--open` 复查并开放，或在开放前用 `--recover` 恢复原批次，确认后再用 `--open`。
- 真实验收用 `--apply TOKEN --hold --trial`，仅接受已开放账户的一次性验收票据。管理员在 admission/tickets 下用 UID 和随机 48 位十六进制值组成文件名 `UID-TICKET`，内容为短期有效的 Unix 到期秒数，供 slurm 读取和删除。仅对验收命令设置 NPU_JOB_TEST_TICKET，过期或未消费的票据由管理员核对后移除。禁止直接开放验收批次。
- 验收排空后运行 `npu-job admin reset --recover`，自动归档验收批次并恢复原批次，仍然禁提。此时可重新预览、执行最终归零，或恢复原准入。要把 1 号留给用户，最终归零后只做只读检查。
- 中断后先查看 `--archives` 和服务日志。保留维护标记和归档，修复磁盘、服务或数据库故障后用 `--recover`。切换前的失败会尝试恢复原来服务。切换后的恢复要求站点配置与归档一致。开放决定持久化之后，恢复命令只完成开放，禁止倒回旧数据。已有用户作业时先保护当前批次，在隔离环境恢复旧档核查。
- 归零后只用本批次编号操作作业。旧脚本里的 cancel 或 scancel 可能命中新作业。默认日志按 JobID 和批次短码命名，重排追加。原生 sbatch、SBATCH_OUTPUT、自定义日志和检查点路径由使用者管理。历史 --keep 容器仍可用 podman ps -a 查找，按容器 ID 和原配置保存。用户侧旧索引和配置不会被归零工具遍历或删除。
