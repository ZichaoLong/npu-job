# 原生构建与兼容范围

| 输入 | SHA-256 |
|---|---|
| `slurm-25.11.9.tar.bz2` | `d238138c6c029045f3764b75f142171266992d07f47970e089fae386b1031cdb` |
| `slurm-npu-job-25.11.9-2.product.aarch64.rpm` | `6e1f9961cc5cc512494181386266447159c575d871e123529f44492f27684e6c` |

公开源码归档保留上游许可证。原生 RPM 使用同一版 Slurm，加上控制器授权补丁、回环监听补丁、设备 BPF 不可用时拒绝无约束启动的补丁及作业任务插件。host 与 shared 两个插件从同一份 C 源码在同一个 Slurm 构建树编译，随 RPM 安装。 [Slurm 官方下载](https://download.schedmd.com/slurm/slurm-25.11.9.tar.bz2)

当前二进制面向 HCE 2.0 aarch64。重建时，在有 HCE 签名软件源的构建主机上，以 root 在仓库根执行以下命令。依赖安装在独立构建根中，rpmbuild 以专用普通账号运行。可以用 `NPU_JOB_BUILD_ROOT` 指向独立的绝对目录。

```bash
bash source/build-root.sh artifacts/slurm-25.11.9.tar.bz2
```

默认输出位于 `/var/lib/npu-job-buildroot/build/rpmbuild/RPMS/aarch64/`。软件包名、依赖、补丁和构建选项见 `source/slurm-npu-job.spec`、`source/build-root.sh`。重新编译的 RPM 带有构建时间，需重新验收，并将新摘要登记到 `source/bundle/layout.py` 和本页。

CANN 后端使用连续编号的逻辑数据设备及控制设备，解析 `npu-smi info` 的库存和进程表。作业内的应用编号由运行时查询，默认加载 `libacl_rt.so`。若运行时把这组 ACL 函数导出在另一动态库，可在部署清单设置 `site.runtime_library`。内核设备授权、设备 ACL、驱动释放和计算连通性均须在目标机验收。原生授权格式为 32 位无符号掩码，单后端清单可配置 1 至 32 个连续 ID 的逻辑设备。
