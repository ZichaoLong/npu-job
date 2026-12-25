---
name: npu-job
description: Submit, inspect or connect to NPU jobs on an npu-job cluster. Use for 申请 NPU, 排队, QoS, 作业步, images, device allocation, preemption and checkpoint recovery.
---

# NPU 作业

在目标集群的登录端执行命令。先核对 `npu-job --version` 和 `npu-job policy --json`。按 `access.submission`、`access.allowed_qos` 和当前规则决定下一步。若 `access.access_mode` 为 `direct`，暂停提交作业，先看本人直用权限。权限未知时向站点核实。查 `npu-job status --json` 时留意队列和硬件各自的采样时间。

## 选择运行方式

- 先看 `npu-job queue --json`。已有本人的合适作业可用 `npu-job connect JOBID`，可同时连接多个附加终端，退出附加终端不会取消原作业。交互作业须保留主终端。按 `npu-job policy --json` 的 `rules.interactive_seconds_by_qos` 查时限，`null` 表示可不限时。旧版缺少该字段时按 `interactive_seconds`。脚本可用 `npu-job connect JOBID -- COMMAND`。
- 在项目目录提交 `npu-job submit --json -n 2 -- python train.py`，按实际需求选数量。需要终端时用 `npu-job submit --interactive`。先查本站软件环境帮助，在同一个 shell 加载环境并提交。宿主连接步继承发起连接的终端环境。
- 镜像任务用 `npu-job submit --image IMAGE -v "$PWD:/work" -w /work -- python train.py`。确认本地 Podman 镜像和容器内依赖。按需挂载代码和输出路径。默认连接既有容器，`connect JOBID --host` 进入宿主作业步。详见 `/usr/local/share/npu-job-images.md`。
- `npu-job show JOBID --json` 查等待原因、阻塞者、临时借卡、同档保障与累计持卡时限。按需查 `npu-job help prefer`、`hold`、`resume`、`cancel`。确认用户意图和作业身份后再更改队列。完整规则见 `/usr/local/share/npu-job.md`。

## 每次获配

在宿主作业步用 `npu-job allocation --json`，容器内读 `/run/npu-job/allocation.json`。设备可能变化。用户程序可以在授权范围内自行组织工作。运行时编号、连接步和自动化字段见[资源接口](references/allocation.md)。

脚本被抢占且有剩余时间时，原命令可能用原 JobID 重新执行。让程序识别最近一次完整检查点。在镜像中用持久挂载保存。收到批处理信号 SIGUSR1 后尽快保存，考虑信号转发及更早的时限。交互回收、到时和主存压力终止的处理见作业手册“抢占与接续”。
