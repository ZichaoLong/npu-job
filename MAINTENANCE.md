# 开发、发布和核对部署

先查[关键接口与故障边界](manuals/decisions.md)。main 是唯一开发线。候选、已发布、已部署和实机通过分别记录。只在产品与现场验收通过后发布正式标签。

修改策略时先在设计第一层写清要改善的偏好或公平性，再核对第二层的规则、代码与可重复用例。发布版本位于 `source/product.py`，队列返回的策略版本位于 `source/common.py`。每次部署单独登记源码提交、产品标签、发行包 SHA-256、profile 和已执行的验收。

| 改动范围 | 实现 | 核对入口 |
|---|---|---|
| 个人保障、计时、卡时、回收、回填与交互顺序 | `source/policy.py`、`service.py` | `source/tests/` 中的策略用例、队列参照与周回放 |
| 作业授权、执行、回收回执 | Lua 提交钩子、控制器补丁、`site_grant.h`、`task_npu_job.c`、`node.py` | 隔离安装验证、真实设备验收、`npu-job admin audit` |
| 驱动清单、应用编号、设备 ACL | `source/adapters/cann.py`、任务插件、`host/devices/`、udev 模板 | 对照每个逻辑 ID、进程归属及核准作业步能打开的设备 |
| 用户入口 | `source/cli.py`、`source/arguments.py`、`source/completion.py`、`source/packaging/npu-job-completion`、`source/web/`、`manuals/user.md`、`host/login/` | `npu-job show JOBID`、HTTP 队列、两种交互终端 |
| 布局与生命周期 | `source/bundle/`、`source/packaging/`、`host/shared-pool/` | `npu-job-site inventory`、`verify`、隔离退役后的 ACL 与数据库 |

主存保护的主机组件和示例在 `host/shared-pool/`，与安装器管理的作业服务分开升级。改动时执行 `source/tests/memory_cases.py` 所在的全套回归，并依照[验收说明](manuals/verification.md)完成隔离实验。网页扩展列的声明、投影和渲染分别位于 `pages.py`、`resources.py`、`monitor.js`，用 `tools/check-web-resources.js` 验证单个来源失效和数值排序。

在仓库根执行策略回归和固定种子的周回放。周回放输出到指定目录，可更改 `--devices` 比较容量对等待与利用率的影响。

```bash
python3 -B tools/test-policy.py
python3 -B source/tests/week.py /tmp/npu-job-week --devices 8
python3 -B source/tests/audit_week.py /tmp/npu-job-week
python3 -B source/bundle/build.py dist
```

在两台独立的、可销毁的 HCE 虚拟机中分别以 root 执行。要求主机名 `npu-lab01`、内核参数 `npu_lab=1`、无设备直通、合成用户 labuser、真实 systemd 与可启动的 MUNGE 和 MariaDB。校验后解包到 /release。shared 测试需先装开发池并预留 CPU 0。用例创建测试用户、合成设备、真实 Slurm 服务和专用数据库。每次使用全新镜像。升级演练另将核过摘要的 2.7.1 解包目录放在虚拟机的 `/previous`，执行下述测试时增加 `NPU_TEST_UPGRADE=1`。该分支验证升级、回退、再次升级和账户、冻结状态及批次保留。物理计算与通信、驱动释放和宿主 PAM/systemd 启动须在目标硬件另行验收。

```bash
NPU_TEST_RESOURCES=host NPU_TEST_DEVICES=32 bash /release/qualification/live-role.sh
NPU_TEST_RESOURCES=shared bash /release/qualification/live-role.sh
```

更新发布时核对可信标签、原生输入哈希、ABI 及安装器支持的源版本。保存用户准入、账本和退役清单。运行服务只加载管理员安装的发行文件。 [原生构建](artifacts/README.md) · [设备验收](manuals/verification.md)

## 镜像作业

用 `source/tests/container_jobs.py` 检查命令行、可见范围、重排和清理。现场测试使用实际登录会话的运行目录与用户总线，独立项目和临时 HOME 隔离测试数据。核对宿主上容器进程、conmon、附加终端分别属于对应 Slurm 作业步。Podman 的 start 和 exec 可能向用户管理器申请新 scope，单独检查 create 的 cgroup 参数不够。每次升级运行时都要复验这项行为和强制结束。更多步骤见[验收指南](manuals/verification.md)。

## 用户文档

四个 QoS 的简明说明和常用命令示例统一维护在 `source/guide.py`。终端直接读取它们。网页作业手册在 `source/web/guide.html` 排版，生成器同步 QoS 列表，网页按站点规则填入设备数、时限和保障表。Markdown 版本由 `manuals/user.md.in` 生成。镜像手册的 Markdown 和网页共用 `manuals/images.md.in`。NPU 调度规则页从两层设计文档的用户相关章节生成。站点指南、站点采样服务与其他产品手册由各站点或供应项目独立维护。

修改后，在安装了 markdown-it-py 的开发环境运行 `python3 -B tools/render-guides.py`，用 `--check` 检查，并一同提交生成结果。安装发行包只需既有的运行依赖。

## 网页和采样

在 `source/web/pages.py` 维护可选页、站点设置和静态片段的白名单。`portal.js` 提供导航和复制，`web.js` 负责作业和手册数据，`monitor.js` 绘制设备与可选的资源面板。`resources.py` 只读本地发布者提供的公开字段。`status_data.py` 在网页进程内按文件标识复用硬件数据，仍逐次读取队列并判断时效。部署契约见[管理员手册](manuals/admin.md)。

用 Playwright CLI 打开待验收的任一栏目，在仓库根执行 `playwright-cli run-code --filename=tools/check-web-typography.js`，检查各栏目在桌面和窄屏下的页首、导航、字号、锚点和复制按钮。再用真实终端验证作业、镜像和设备归属，断开可选发布者验证队列仍能读取。切到后台或离开资源面板后，页面应停止询问发布者。

在启用站点资源的网页执行 `playwright-cli run-code --filename=tools/check-web-resources.js`。脚本在临时标签页用合成账户检查可选显示名、搜索、排序、窄屏换行、切页复用、全站配额提醒、冷启动和中断恢复。另用站点接口核对可见范围，检查关闭显示名时响应中没有该字段。

`source/telemetry.py` 由现有硬件计时器调用。`source/tests/portal.py` 覆盖时间窗口、身份映射、采样源独立失败、静态扩展和公开字段投影。改变采样逻辑后，现场核对物理 ID、设备有负载和空闲两种状态，跨越一小时独立复算三个时间窗口，核查快照只含聚合数据。监控对调度没有写入权限。

## 默认展示与异常提示

按用户要完成的操作组织入门步骤。先判断用户是否需要改变操作，低频限制放入对应的详情、错误提示或专题文档。只在相关面板显示提醒，正常时给出简明状态，故障时标出数据来源、范围与时效。界面简化不缩小可查询范围。新增指标复用现有采样，核对无站点配置时的行为。

作业停止原因和后续操作维护在 `source/guide.py` 的 `OUTCOMES`，同步核对调度器的终态处理与 CLI，再生成网页和 Markdown。检查手册折叠内容、锚点、打印及长命令换行。站点身份、额度与路径由部署方维护。

发行前用 `python3 -B source/bundle/qualification/direct-access.py NEW_RELEASE OLD_RELEASE` 检查两种角色的新装、升级、回退和移除。传入解包目录。单机角色还会在隔离目录测试直用名单、配置漂移、写入故障与进程中断。现场仍须验证设备和主机规则。

## 跨版本与替换机验收

- 在客户机从两个经核验的归档解包得到 NEXT 和 PREV。执行 `python3 -B "$NEXT/qualification/direct-access.py" "$NEXT" "$PREV"` 及 `python3 -B tools/check-tty.py`。核实权限切换、打断、升级、撤销、PTY 断开和停止信号。
- 在客户机运行 `python3 -B tools/test-portal.py` 提供临时合成数据，浏览器打开 http://127.0.0.1:18736 。按需用 Playwright 调用 tools/check-web-access.js、check-web-primary.js、check-web-resources.js、check-web-typography.js。检查标识与状态、时限、详情、错误恢复和窄屏。测试结束终止本次启动的测试服务器。
- 在独立的一次性 HCE 客机中，按前文运行 live-role.sh，每次重建干净客机。指定 `NPU_TEST_UPGRADE=1` 或 `NPU_TEST_MIGRATION=1` 时将上一可信归档解包到 /previous。分别覆盖策略回退、额外授权和独立维护门。用 `NPU_TEST_REPLACEMENT=1` 验证合成作业、关闭旧控制器、空白重装、错误批次拒绝、恢复预览和计费回读。客机里不使用真实凭据、作业、设备和生产快照。
- 系统级模拟只能证明受测软件路径。开放前还需要[实机验收](manuals/verification.md)。设备异常和操作中断时保留维护门与恢复依据，确认归属再重试。
