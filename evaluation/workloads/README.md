# 六题工作负载

[采样与终验](SAMPLING.md) · [轨迹格式](trajectories/README.md) · [构图方法](graphs/README.md) · [回放指引](REPLAY.md) · [三系统结果](../test1-e2e/README.md)

| 任务 | 交付协议 | BPO 命令轨迹 | BPO 结构 | 主干 + 侧枝 TOOL |
| --- | --- | --- | --- | ---: |
| Maven | [Log4j2 离线构建](tasks/maven/contract.py) | [maven.jsonl](trajectories/bpo/maven.jsonl) | [maven.json](graphs/bpo/maven.json) | 37 + 84 |
| fastText | [Yelp 分类训练](tasks/fasttext/contract.py) | [fasttext.jsonl](trajectories/bpo/fasttext.jsonl) | [fasttext.json](graphs/bpo/fasttext.json) | 22 + 7 |
| C4 | [分片和还原](tasks/c4/contract.py) | [c4.jsonl](trajectories/bpo/c4.jsonl) | [c4.json](graphs/bpo/c4.json) | 10 + 7 |
| Cython | [pyknotid 原生扩展](tasks/cython/contract.py) | [cython.jsonl](trajectories/bpo/cython.jsonl) | [cython.json](graphs/bpo/cython.json) | 55 + 88 |
| Xarray | [Dataset.reset_index](tasks/xarray/contract.py) | [xarray.jsonl](trajectories/bpo/xarray.jsonl) | [xarray.json](graphs/bpo/xarray.json) | 29 + 35 |
| PDF.js | [字体切换](tasks/pdf/contract.py) | [pdf.jsonl](trajectories/bpo/pdf.jsonl) | [pdf.json](graphs/bpo/pdf.json) | 74 + 72 |

BPO 按实际执行顺序保存 520 条 TOOL、30 条 ARTIFACT、30 条 VERIFY。发现阶段与回放主干命令相同，只保存一次。每题的单一版本包含已采用的修改。原始反馈、模型记录和私有终验输入留在实验机。

[PaTR](../test1-e2e/patr/README.md) 记录逐代四路比较、保存的父状态及剪枝终验。[TVCache](../test1-e2e/tvcache/README.md) 记录四条提交来源、实际共享边界和末波后继。两种策略沿用上表任务名，在 [graphs](graphs/README.md) 和 [trajectories](trajectories/README.md) 下分策略维护。

## 测试分工

| 改动 | 在仓库根运行 |
| --- | --- |
| 入口与快速检查 | `evaluation/run.sh test` |
| 当前轨迹、图、表 | `evaluation/run.sh check` |
| 三系统预算、回执、目录 | `evaluation/run.sh test e2e` |
| 公共采样、构图或回放 | `evaluation/run.sh test rollout` |
| 虚机规格或单题工具 | 按范围选 `test guest`、`test c4` 或 `test maven` |
| 在实验机核对实际命令与计量 | `sudo -n evaluation/run.sh e2e verify --raw` |

[采样](common/sampling/)、[构图](common/graphs/)和[回放](common/replay/)共用实现。任务差异在 [tasks/](tasks/)，VM 由 [runner/](runner/) 驱动。完整离线测试可执行 `evaluation/run.sh test all`。
