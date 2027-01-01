# BPO 三系统结果

[整图时间与终验](README.md) · [逐题切点](WORKLOADS.md) · [复算与验收](ACCEPTANCE.md)

A 使用上游 AgentENV 与 OverlayBD，构建 `002da420`。S 使用本项目的 TrEnv-X 同栈代理。S、I 使用同一 `standard-kvm-batched-report` 构建 `946901b4`，共享同题只读制备后备。I 启用 indexed 交接，宿主沿用 Linux 原生回收。三组都保留客机 DAMON，保存时不手动清缓存。

## 峰值与累计内存

峰值取整个宿主 cgroup 的 `memory.peak`。累计内存为回放窗口内组内存占用对时间的积分，单位 GiB·s。两表都按 **A 32 GiB、S 12 GiB、I 12 GiB** 排列。

| 任务 | A 峰值 GiB | S 峰值 GiB | I 峰值 GiB | A 累计 | S 累计 | I 累计 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| [Maven](maven/cost.csv) | 7.963 | 6.518 | 4.977 | 1575.6 | 1222.0 | 850.4 |
| [fastText](fasttext/cost.csv) | 13.363 | 8.096 | 6.656 | 3697.7 | 2450.4 | 2221.3 |
| [C4](c4/cost.csv) | 13.011 | 9.440 | 8.042 | 1390.4 | 815.8 | 652.8 |
| [Cython](cython/cost.csv) | 4.974 | 4.132 | 3.593 | 760.8 | 625.8 | 542.5 |
| [Xarray](xarray/cost.csv) | 4.080 | 3.324 | 3.303 | 390.4 | 295.9 | 291.3 |
| [PDF.js](pdf/cost.csv) | 9.973 | 8.319 | 8.143 | 4023.3 | 3175.5 | 2837.6 |

本轮 I 在六题的峰值和累计内存均低于 S。S 与 I 的峰值差在 Maven 约 1.54 GiB，在 Xarray 约 0.02 GiB。I 在 C4、fastText 的整图时间分别比 S 多约 2.58 秒、1.89 秒。各系统整组均无触顶、OOM 或宿主扫描增量。整组差值无法直接归因于共享文件页，客机 DAMON 计数也不能跨分支相加。

## 复用来源与离线复算

| 任务 | A 执行 | S、I 执行 | 执行登记 |
| --- | --- | --- | --- |
| Maven | `RMe2jvUV` | `PVAOMcr8` | [来源](maven/source.json) |
| fastText | `YWAe0bwp` | `r8kzltdu` | [来源](fasttext/source.json) |
| C4 | `JfZxEGsr` | `YCLoDQq2` | [来源](c4/source.json) |
| Cython | `Qary7D1J` | `d74AMQ10` | [来源](cython/source.json) |
| Xarray | `LEq2ltoY` | `59r5DeQP` | [来源](xarray/source.json) |
| PDF.js | `RXmhNx5T` | `mUtr3E36` | [来源](pdf/source.json) |

`si_registration` 指核验 S、I 的登记，实际执行批号见 `execution` 和表中对应的 `batch`。`position` 是在原执行批次中的序号。原回执来自不同批次和启动会话，禁止跨批相减单调时钟。`sudo -n evaluation/run.sh e2e verify --raw` 按[复算实现](../../workloads/common/replay/asi_summary.py)回读每份输入和结果并与公开表逐字节比较。
