# 六题的实际命令轨迹

[任务交付](../SAMPLING.md) · [构图与切点](../graphs/README.md) · [结果](../../test1-e2e/README.md)

每题每策略一份 JSONL，按[图](../graphs/README.md)的波次与分支列出全部命令。下表列出原始 BPO 的来源。同波分支并行，文件中的先后只表示分组。主干包括所有 `trunk` 段，同一份命令同时描述发现路径与回放主干。失败工具和未通过终验的分支均保留。

| 轨迹 | 采样编号 | 登记范围 | 主干 TOOL | 侧枝 TOOL |
| --- | --- | --- | ---: | ---: |
| [Maven](bpo/maven.jsonl) | `uTtVJsDu` | `maven-derived-bpo` | 37 | 84 |
| [fastText](bpo/fasttext.jsonl) | `7D880m0m` | `fasttext-fit-bpo` | 22 | 7 |
| [C4](bpo/c4.jsonl) | `40N9xYUg` | `c4` | 10 | 7 |
| [Cython](bpo/cython.jsonl) | `fVJUAI6m` | `cython-derived-bpo` | 55 | 88 |
| [Xarray](bpo/xarray.jsonl) | `gtaDFicw` | `xarrayclean-pytest-bpo` | 29 | 35 |
| [PDF.js](bpo/pdf.jsonl) | `TtCTxBmT` | `pdf-cli-bpo` | 74 | 72 |

每行用 `branch` 和从 1 起算的 `step` 定位。`kind` 区分工具、产物提取和终验。`command` 是完整命令，`timeout` 以秒计，`status` 是冻结预期退出码。TOOL 的 `role` 记录用途。`read_sectors` 和 `write_sectors` 为采样时根盘增量，每扇区 512 字节。两个修改过的工具省略这两项，避免误用旧操作的读写量。

[PaTR](patr/) 的工具读写来自实际采样的本代分支。[TVCache](tvcache/) 的 `verification_sectors` 按验证路径分别列出读、写扇区，四台独立 VM 各自从根执行到提交。这些数值不能作为共享回放的开销，后者见各题的 `cost.csv`。

在仓库根查看 Xarray 限深搜索的完整命令可运行

~~~bash
jq -r 'select(.branch == "b0p2" and .step == 9) | .command' evaluation/workloads/trajectories/bpo/xarray.jsonl
~~~

`evaluation/run.sh corpus verify` 检查路径顺序、保存和释放。实验机上加 `--raw` 可逐项对照已登记的冻结图与采样读写。实际执行使用[导出的冻结包](../REPLAY.md#执行)，包括独立终验所需的私有输入。
