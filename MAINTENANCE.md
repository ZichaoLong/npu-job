# 开发、发布和核对部署

修改策略时先在设计第一层写清要改善的偏好或公平性，再核对第二层的规则、代码与可重复用例。发布版本位于 `source/bundle/layout.py`，队列返回的策略版本位于 `source/common.py`。每次部署单独登记源码提交、产品标签、发行包 SHA-256、profile 和已执行的验收。

| 改动范围 | 实现 | 核对入口 |
|---|---|---|
| 个人保障、计时、卡时、回收、回填与交互顺序 | `source/policy.py`、`service.py` | `source/tests/` 中的策略用例、队列参照与周回放 |
| 作业授权、执行、回收回执 | Lua 提交钩子、控制器补丁、`site_grant.h`、`task_npu_job.c`、`node.py` | 隔离安装验证、真实设备验收、`npu-job admin audit` |
| 驱动清单、应用编号、设备 ACL | `source/adapters/cann.py`、任务插件、`host/devices/`、udev 模板 | 对照每个逻辑 ID、进程归属及核准作业步能打开的设备 |
| 用户入口 | `source/cli.py`、`source/arguments.py`、`source/completion.py`、`source/packaging/npu-job-completion`、`source/web/`、`manuals/user.md`、`host/login/` | `npu-job show JOBID`、HTTP 队列、两种交互终端 |
| 布局与生命周期 | `source/bundle/`、`source/packaging/`、`host/shared-pool/` | `npu-job-site inventory`、`verify`、隔离退役后的 ACL 与数据库 |

在仓库根执行策略回归和固定种子的周回放。周回放输出到指定目录，可更改 `--devices` 比较容量对等待与利用率的影响。

```bash
python3 -B tools/test-policy.py
python3 -B source/tests/week.py /tmp/npu-job-week --devices 8
python3 -B source/tests/audit_week.py /tmp/npu-job-week
python3 -B source/bundle/build.py dist
```

在两台独立的、可销毁的 HCE 虚拟机中分别以 root 执行。要求主机名 `npu-lab01`、内核参数 `npu_lab=1`、无设备直通、合成用户 labuser、真实 systemd 与可启动的 MUNGE 和 MariaDB。校验后解包到 /release。shared 测试需先装开发池并预留 CPU 0。用例创建测试用户、合成设备、真实 Slurm 服务和专用数据库。每次使用全新镜像。物理计算与通信、驱动释放和宿主 PAM/systemd 启动须在目标硬件另行验收。

```bash
NPU_TEST_RESOURCES=host NPU_TEST_DEVICES=32 bash /release/qualification/live-role.sh
NPU_TEST_RESOURCES=shared bash /release/qualification/live-role.sh
```

更新发布时核对可信标签、原生输入哈希、ABI 及安装器支持的源版本。保存用户准入、账本和退役清单。运行服务只加载管理员安装的发行文件。 [原生构建](artifacts/README.md) · [设备验收](manuals/verification.md)

## 镜像作业

用 `source/tests/container_jobs.py` 检查命令行、可见范围、重排和清理。现场测试使用实际登录会话的运行目录与用户总线，独立项目和临时 HOME 隔离测试数据。核对宿主上容器进程、conmon、附加终端分别属于对应 Slurm 作业步。Podman 的 start 和 exec 可能向用户管理器申请新 scope，单独检查 create 的 cgroup 参数不够。每次升级运行时都要复验这项行为和强制结束。更多步骤见[验收指南](manuals/verification.md)。

## 用户文档

四个 QoS 的简明说明和常用命令示例统一维护在 `source/guide.py`。终端直接读取它们。简明网页在 `source/web/index.html` 排版，QoS 列表和镜像作业段落由生成器更新，站点数值由队列快照提供。Markdown 手册由 `manuals/user.md.in`、共享说明和示例以及调度器的 `public_rules()` 生成。“规则与示例”网页直接从两层设计文档的用户相关章节生成。修改后，在安装了 markdown-it-py 的开发环境运行 `python3 -B tools/render-guides.py`，用 `--check` 检查，并一同提交生成结果。安装发行包只需既有的运行依赖。

调整网页排版后，用 Playwright CLI 打开待验收的站点，在仓库根执行 `playwright-cli run-code --filename=tools/check-web-typography.js`，检查桌面和窄屏下的正文强调与概览数字。
