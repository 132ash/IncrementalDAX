# 五个外部任务：输入、历史基线与验收边界

2026-12-09 将 `origin/feat/agentenv-five-workloads` 的有效适配选择性整合到主干。本页浓缩提交 `d0987e6` 的 2026-11-09 测量记录；**本轮只做离线回归，没有重新运行五项真实任务**。历史数值不能当作本机、新内核或 IDAX 的新测量。

固定输入仓库为 `https://github.com/RyanShen30/AgentSandboxWorkloadResults`，提交 `cbe767b2aa23ceb59875b1cb0a7a6141c749312a`，完整轨迹按 `provenance/agentenv-runs.json` 的 primary 选择。配置中的 run、输入 SHA256、C 辅助程序 SHA256、镜像及资源预算均须匹配；不重新生成动作或自动重跑失败步骤。

| 任务 | 动作 | 内存 / vCPU | 冻结配置 | 原检查范围 |
|---|---:|---|---|---|
| Log4j2 | 10 | 8192 MiB / 2 | [配置](../configs/external-apache__logging-log4j2-measured.json) | 同一 Bash 保留状态；Maven 编译成功、五条 class 路径；原命令跳过测试 |
| HF 模型推理 | 11 | 8192 MiB / 2 | [配置](../configs/external-hf-model-inference-measured.json) | CPU 正负情感样例；显式禁用该 guest 的 Xet，走 Hub HTTP |
| PDF.js #20957 | 5 | 8192 MiB / 2 | [配置](../configs/external-mozilla__pdf.js-20957-measured.json) | 两轮各 1127 specs、0 failures、56 pending |
| 数据集 token 计数 | 16 | 8192 MiB / 2 | [配置](../configs/external-count-dataset-tokens-measured.json) | 原 26 行输入，答案 79586；不是完整大数据集 |
| CompCert | 318 | 32768 MiB / 2 | [配置](../configs/external-compile-compcert-measured.json) | 九处后台完成等待、原编译器编译运行检查 |

每个动作的实际退出码必须严格匹配参考，参考非零动作数按上表顺序为 1 / 4 / 0 / 1 / 33。Log4j2 原检查器使用 `pipefail`，实际和预期均为 **141**，仍单列为 `FAIL`；轨迹匹配 `PASS` 不把检查器改记成功。其余四项原检查器为 0。这里的局部功能与产物检查不等价于官方隐藏验收。

## 镜像来源与固定本地 OCI

五项均要求完整、只读本地 OCI 布局，经 manifest/config/layer digest、linux/amd64 和 rootfs diff IDs 校验后交给原生 AgentENV 转换；入口不回退到远程 registry。

| 任务 | 原镜像来源 | 身份说明 |
|---|---|---|
| HF | `docker.io/alexgshaw/hf-model-inference@sha256:0ef475aebda8abb8cbf3a1d97aee8ac4b09ca9720550e25a4a46a47930cd3bad` | 源为多平台索引，运行请求使用 primary 确认的平台 manifest |
| PDF.js | `localhost/asbp-pdfjs:484518614d75` | 本地固定构建，必须核对配置中的 image_id 与 primary OCI |
| Log4j2 | `localhost/asbp-log4j2:204d8251295d` | 原 primary 已清理；历史实跑显式采用固定输入重建，字节不相同 |
| token 计数 | `docker.io/alexgshaw/count-dataset-tokens@sha256:9c513c4ba342bd95be501f6f5eadd4806a2b18749c87c251615825100130232d` | 精确匹配 primary |
| CompCert | `docker.io/alexgshaw/compile-compcert@sha256:f60236a4fe55bbb3c573210fe0fcd91551f4ee97c417453cd4985be074b35411` | 精确匹配 primary；32 GiB 仅对该固定镜像显式开放 |

Log4j2 固定源码为 `204d8251295dfa816b9b28d8d9cfaebab500f415`，基础镜像为 `ghcr.io/jetbrains-research/envbench-jvm@sha256:e6dbfbdc8f67e420b029440eb54988514bf7d9eca005ce5bad530a823414d388`，Containerfile SHA256 为 `ec21d8411ff88efa4a1df1fb53846192ab32383b9e99c4d2c1c8adece52133ff`。历史实跑 manifest 为 `sha256:16af38e068d0de35a0bda38b675e2c57a6fc91c67e17edd1f267e44963ca1fc6`，primary 为 `sha256:62640316ab1c15923796d7731028e8bdc594c8cbce2243d5d1db522912b5a990`。采用重建时须在配置中显式提供 `log4j_rebuilt_origin` 路径及 SHA256；默认配置不静默接受替代镜像。

## 历史单沙箱基线（2026-11-09）

| 任务 | 任务窗口秒 | 工具累计秒 | 终点 PSS/N MiB，N=1 | 初始下层 mincore MiB | 下层文件数 |
|---|---:|---:|---:|---:|---:|
| HF | 134.101 | 120.524 | 927.129 | 1578.855 | 6 |
| PDF.js | 200.226 | 184.101 | 1931.742 | 2048.020 | 9 |
| Log4j2 | 309.470 | 292.015 | 1986.125 | 2568.371 | 11 |
| token 计数 | 107.219 | 100.530 | 1076.191 | 461.801 | 5 |
| CompCert | 2097.039 | 1975.020 | 3367.691 | 281.691 | 3 |

任务窗口从控制器入口、创建前开始，至原轨迹及结果下载结束；终点查询、原检查和清理另计。工具时钟与 host 时钟不直接相减。guest meminfo 与 host 普通计数目标周期为 0.1 秒，绑定实际 sandbox 的 VMM PSS 为 1 秒；CompCert 可用 `guest_meminfo_light.c`，不要求 guest 中存在 Python。

PSS、guest Cached、host current/file 和下层 mincore 范围不同且可能重叠，不相加构造总内存。下层按 device/inode 去重，upper 等未查询对象未知；采集 CPU 成本不是任务减速率。这些历史值没有统计重复、压力、多调度或采样开关对照，期间失败现场和纠正重跑仍在历史记录中。

## 当前入口与复核

准备固定输入、OCI 布局、`runtime/bin/aenv` 和自有源服务后，使用 Python 通用入口。预检不会启动 guest，真实运行需要 root 与隔离存储权限；磁盘预算和归属检查沿用现有平台。

```bash
python3 -B scripts/check_external_five.py /path/to/AgentSandboxWorkloadResults \
  results/pdfjs-preflight --task mozilla__pdf.js-20957 --oci-input /path/to/pdfjs-oci
python3 -B scripts/run_host_external_workload.py \
  configs/external-mozilla__pdf.js-20957-measured.json \
  /path/to/AgentSandboxWorkloadResults --oci-input /path/to/pdfjs-oci
```

如需经已批准的本地代理访问工具依赖，显式使用 `--guest-proxy-port PORT`；镜像仍走固定本地 OCI。CompCert 的工具/控制器/native/workflow 预算为 14400/16200/16800/17400 秒，其余四项为 3600/5400/6000/6600 秒，超时即失败并保留现场。五任务已有固定终点采集配置，不叠加旧任务的 `--endpoint-metrics`。

如有[原独立仓库](adapt/PROVENANCE.md)的 Git 归档，将 `ASB_GIT_DIR` 指向其 Git 元数据目录，再查询历史证据。

```bash
git --git-dir="${ASB_GIT_DIR:?}" show d0987e6:docs/records/EXTERNAL_FIVE_MEASUREMENT_20261109.md
git --git-dir="${ASB_GIT_DIR:?}" ls-tree -r d0987e6 docs/records/evidence/external-five-20261109/
```

本次保留离线测试中的合成 OCI、25 个控制器成功/故障组合、外层超时/清理、报告口径与长运行预算检查。离线通过不代替真实镜像、网络、KVM 和新内核上的运行验收。
