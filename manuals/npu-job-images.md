# 镜像手册

镜像是一份可以反复使用的软件环境。每次作业获配时，系统用你选择的镜像启动一个独立容器。

**修改代码，保存到挂载目录。修改环境，保存为新镜像。保留训练进度，将检查点写入挂载目录。**

容器内可读 `/run/npu-job/allocation.json`，`devices` 是本轮作业的宿主编号，`allocation_id` 标识这次分配。它是启动快照，连接已有容器时不会刷新。实时状态请从宿主查询。

## 用镜像运行作业

在作业外用 `podman images` 查看已有镜像，把 `IMAGE` 换成镜像名或 ID。提交时固定镜像版本，不自动拉取。进入项目目录，选择训练或交互调试。

**运行训练**

```bash
npu-job submit --image IMAGE -v "$PWD:/work" -w /work -- python ./train.py
```

**打开调试终端**

```bash
npu-job submit --interactive --image IMAGE -v "$PWD:/work" -w /work
```

获配后才会启动容器。卡数、排队、保障和时限与其他作业相同，详见[作业手册](user.md)。交互默认打开 Bash，镜像需提供 `/bin/bash`。保持主终端打开，可从其他终端同时连接同一个容器。退出附加终端后原作业继续运行。脚本作业省略运行命令时使用镜像的默认命令。

## 让容器看到代码和数据

`-v "$PWD:/work"` 将当前项目挂到容器内的 `/work`，`-w /work` 指定启动目录。默认不挂载项目和家目录。环境依赖由镜像提供。

```bash
npu-job submit --image IMAGE -v "$PWD:/work" -w /work \
  -v /path/to/data:/data:ro -- python ./train.py
```

把 `/path/to/data` 换成数据目录。`:ro` 表示只读。训练程序可以读 `/data`，将检查点写进 `/work` 下的目录。多份作业写入同一挂载目录时，建议各用自己的输出子目录。

## 连接正在运行的容器

```bash
npu-job connect JOBID
npu-job connect JOBID -- python -V
npu-job connect JOBID --host
```

第一条进入这份作业的同一个容器，第二条只运行一次命令。第三条在已获配的宿主机上打开终端。退出附加终端后，原任务继续。新终端有自己的 shell，原终端临时设置的变量可能需要重新设置。

### 停止作业和手动启动容器

`npu-job cancel JOBID` 取消整份作业。在作业外用 `podman stop` 停止主容器也会让主任务结束。手动另起的容器由你管理，连接、保留和自动清理只跟踪 `--image` 启动的主容器。

## 安装依赖，保存成新镜像

想让下一份作业继续使用新装的软件，提交交互作业时加 `--keep`。

```bash
npu-job submit --interactive --image IMAGE --keep
```

1. 在容器里安装、验证依赖，记下 JobID。输入 `exit` 退出主终端，交还设备。
2. 在作业外运行 `npu-job show JOBID`，复制其中的 `podman commit` 命令，使用自己的新标签。
3. 用 `podman images` 核对新镜像并测试。确认可用后，用 `podman rm 容器ID` 删除停止的容器。

**保留容器与保存镜像是两步操作。** `--keep` 仅用于交互镜像作业。保留的容器仍占用磁盘。保存镜像会包含容器中写入的文件，可能包括凭据，请在分享前检查。挂载内容与进程运行状态不会被打包。

### 保存命令与失败重试

保留命令中的 `--config`，以恢复镜像原来的默认启动设置。保存失败时，保留停止的容器，清理空间后重试。

## 抢占后使用哪个容器

| 场景 | 容器和进度 |
| --- | --- |
| 重新连接、回填原地转正 | 当前容器和运行中的程序都保留 |
| 同一镜像提交多份作业 | 每份作业有独立可写层，共用的可写挂载会互相影响 |
| 脚本作业被抢占，仍有剩余时间 | 再次获配时，用提交时的镜像 ID 启动新容器。请从挂载目录中的检查点恢复进度 |
| 交互作业被抢占 | 会话结束，需要时重新申请。加了 `--keep` 可以在退出后另存环境 |
| 默认退出 | 临时容器被移除，挂载目录中的文件仍在 |

查看[作业手册](user.md)中的“抢占与接续”，确认作业是否会重排。

### 镜像标签和挂载文件变更

例如提交后更新了 `project:v1` 标签，原作业再次获配时仍使用提交时的版本，挂载目录中的代码和检查点则以重新启动时为准。设备编号可能变化。请让原启动命令能从最近一次完整检查点继续，容器内的临时安装不会自动恢复。

## 构建与导出镜像

在作业外使用 Rootless Podman。项目有 Containerfile 时，可以直接构建镜像并导出可迁移的归档。

```bash
podman build -t localhost/project:v1 .
podman save --format docker-archive -o project-v1.tar localhost/project:v1
```

使用 `podman load` 或 `docker load` 导入。导入和导出可能需要较多临时磁盘空间。迁移前确认目标机器的 CPU 架构、驱动和运行环境，并单独保留代码与检查点。
