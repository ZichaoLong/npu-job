# NPU Job

本页对应 main 的 2.8.0 候选。生产部署请从 [正式发行](https://github.com/ZichaoLong/npu-job/releases/latest) 选取版本并使用对应手册。2.7.1 缺少新版直用切换、primary 不限时交互和异机恢复。开发与实机验收分开进行。

使用 `npu-job help skill` 查看随包 [AI Skill](skills/npu-job/SKILL.md) 和注册方法。宿主作业内用 `npu-job allocation --json` 读取本轮授权。

NPU Job 为多人共用的加速器服务器安排交互调试和可接续的脚本作业。空闲时可以借用整池设备，忙时按作业的 QoS、剩余保障、等待时间和实际用量分配。每个账户的 `standard` 和 `priority` 作业合计最多有一份享受正式保障，同档交互作业可以在规定的让位次数内先启动。用户用 `npu-job` 提交和查看作业，网页显示同一份队列、设备分配和保障余额。

| 想了解什么 | 入口 |
|---|---|
| 提交脚本作业、进入交互终端、查看为何还在等 | [用户手册](manuals/user.md) |
| 用 Podman 运行训练、保存调试环境、从检查点接续 | [镜像手册](manuals/npu-job-images.md) |
| 调度偏好、公平性和详细规则 | [两层产品设计](manuals/design.md) |
| 准备驱动、设备权限，选择 CPU 和主存策略 | [主机设置](manuals/host.md) |
| 安装、启动、卸载原生 Slurm 和 NPU Job | [安装手册](source/bundle/README.md) |
| 准入、备份、归零、恢复和维护已有部署 | [管理员手册](manuals/admin.md) |
| 修改规则、验收驱动或发布新版本 | [开发与维护](MAINTENANCE.md) · [验收指南](manuals/verification.md) |

## 部署范围

一个计算后端管理一个设备池，也可以另设登录前端。设备数量、CPU 拓扑和长期 QoS 账户在部署清单中填写。全站直用与调度互斥，管理员可通过 `npu-job admin access` 核对模式。当前发行提供 CANN 设备后端、适配 HCE 2.0 aarch64 和 统一 cgroup v2 的 Slurm 25.11.9 RPM。RPM 包含分配授权补丁和两种资源模式的任务插件。其他驱动、系统或多计算节点需要对应适配和验收。 [原生构建](artifacts/README.md) · [登录与多节点](manuals/multinode.md)

可选用 Rootless Podman 在获配的作业步中运行镜像。集群概览可查看作业、每个设备的获配情况、驱动进程所属账户和最近一小时利用率。管理员可在网页导航中插入静态手册，也可接入站点自己的账户、存储和网络统计。见[管理员手册](manuals/admin.md)。

## 构建和安装

从 [GitHub Releases](https://github.com/ZichaoLong/npu-job/releases/latest) 下载发行归档和同名 SHA-256 文件，或在对应标签的干净克隆中生成离线发行包。构建归档需要 Python 3.9+、GNU tar 和 gzip。

```bash
git checkout v2.7.1
python3 -B source/bundle/build.py dist
(cd dist && sha256sum -c npu-job-site-2.7.1.tar.gz.sha256)
```

管理员在独立目录解包，按主机设置手册准备驱动、ACL、MUNGE 和 MariaDB，把 `profiles/standalone.json` 复制为部署清单并填写实际值。在解包目录运行以下命令。安装器启动服务，`verify` 核对 Slurm、设备授权和网页快照。

```bash
./npu-job-site preflight --profile /root/npu-job-profile.json
./npu-job-site install --profile /root/npu-job-profile.json
./npu-job-site verify
```

部署方把实际 profile、上线提交及哈希、私有账本与验收记录存放在自己的运维目录。日常开发与生产服务使用各自独立的目录。
