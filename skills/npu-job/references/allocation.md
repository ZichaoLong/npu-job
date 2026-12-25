# 资源接口 v1

只消费成功退出的 JSON。失败看 `error.code` 和标准错误。忽略新字段。时间戳为 Unix 秒，容量为字节，未知值为 `null`。

## 作业外

- `policy --json` 提供软件版本、策略版本、公开规则和本账户准入。`access.access_mode` 可为 `scheduled`、`direct` 或 `blocked`。`access.submission_enabled` 表示个人开关，`submission` 包含全站准入。`access.direct_device_access` 为本人直用授权，未知或旧版本缺字段时勿推断可用。`frozen` 表示调度暂停，准入和能否立即开工分别判断。
- `submit --json -- COMMAND` 仅用于脚本。`id` 是提交号，`log` 是默认日志路径，自定义或无法确定时为空。提交结果不确定时先查队列，避免重复提交。`show JOBID --json` 支持单独的数组元素。未找到可见记录会失败。`status --json` 的硬件数据是采样值，不能据此取得用卡授权。

## 作业内

- `allocation --json` 在宿主作业步运行，不打开设备。`job.native_id` 是本次 Slurm 原生编号，`job.id` 是公开作业键，可能含数组元素。启动时快照尚未更新或过期，动态字段暂缺，检查 `partial`，稍后再查。
- 每轮使用 `allocation.id` 作为不透明标识。`generation` 来自重启计数，`attempt` 是调度尝试，允许跳号。调度批次变化后旧 JobID 可能复用。
- `allocation.host_devices` 为整份作业的宿主编号。`step.id` 和 `step.task_id` 来自实际 cgroup。数值步按需查询 Slurm 的步资源。只有数量的部分分配不能确定具体编号，`step.host_devices` 可能为空值。任务绑定还可进一步限制可见性。未知时不要自行扩大使用范围。
- `devices --json` 打开授权设备并尝试用 CANN 核对本进程编号。读 `opened`、`busy`、`denied`、`errors` 和 `mapping_state`。2.8 起 `probed_devices` 列出实际探测范围，明确作业步范围时只探测该步。`mapping_complete` 表示已核对的映射是否覆盖探测范围。`busy` 表示驱动打开返回 EBUSY，`failed` 的 `reason` 可包含 CANN 初始化错误。仅用 `verified` 的 `device_map` 对应 `logical_id` 与 `host_id`。忙碌时不要为探测中断训练。应用可见性取决于它自己的环境。`npu-smi` 可辅助观察利用率、HBM 和进程，无法推断授权或未来空闲。
- `cpu.affinity` 和 `cpu.quotas` 是当前进程可用核及各层 CPU 时间限制。`memory.effective_max_bytes` 是观察到的最小 cgroup 上限，见 `max_scope`。祖先的上限由多个使用者共享。`protection_bytes` 是可取得时主机策略配置的作业保障基数，不预留物理页。实际分配仍可能失败。
- `time.remaining_seconds` 按累计持卡预算扣减，`limit_kind` 区分不限时。2.8 起看 `guarantee_kind`。`until_release` 表示保障随本次持卡结束，`pending` 表示尚未接单，`loan` 表示临时借卡，仅 `timed` 使用 `guarantee_remaining_seconds` 计时。`termination.grace_seconds` 是策略上限。根据当前快照的 `time.state` 判断是否正在交还设备，只有 `saving` 和 `ending` 属于交还阶段。2.7.1 起对应 `termination.active=true`。重新获配或通知撤销后忽略旧通知。按当前 `deadline` 和自身硬时限中较早者处理。检查 `snapshot_at`。主存压力终止没有保存宽限。

## 镜像

`/run/npu-job/allocation.json` 是启动快照，含字符串 `job`、`generation`、`attempt`、`devices` 和 `allocation_id`。无需安装 CLI。它只说明本轮作业，不代表新连接步或当前运行时可见列表，也不能充当授权凭据。用 `connect JOBID --host -- npu-job allocation --json` 得到的是该新宿主步的信息。
