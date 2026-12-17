# 当前工作负载与采样方法

当前比较使用两道软件工程题、[三张冻结图](graphs/)和两条从中裁出的真实应用片段。日常开发先用 Django 检查交接和恢复。只有涉及写回积压或候选覆盖率才启动 Ruff。

| 完整图 | 搜索和验收 | 冻结图规模 | 等额预算 |
| --- | --- | --- | ---: |
| [django-patr](graphs/django-patr.json) | Django #16819 索引迁移优化。四路起步，第 4、7、10 轮按分选择、剪枝和扩展，最多 13 轮 | 39 次工具调用，7 次保存 | 4 GiB |
| [django-tvcache](graphs/django-tvcache.json) | 同题跨批前缀复用，批大小 4、8、8。精确匹配开场命令和历史反馈，保留一个快照 | 136 次工具调用，2 次保存 | 2.25 GiB |
| [ruff-bpo](graphs/ruff-bpo.json) | Ruff #7882 的 f-string 误报。第 1、2、4、6 轮预设分叉，每点派生三路，分波执行 | 90 次工具调用，4 次保存 | 30.5 GiB |

[规模与摘要](../../improvements/evidence/graphs.csv)中的工具调用与评分、终验分开。TVCache 命中工具结果不能推断读到了文件页。上限是整组预算，每 VM 仍为 2 vCPU、8 GiB。Django 以迁移优化的正反例和回归测试终验，Ruff 先离线构建再查行为与 Rust 单测。参考补丁只供独立验收。

### 为什么选这两题

[试采](../../improvements/evidence/sampling.csv)中 Django、Matplotlib、Ruff 的动作期 guest 根盘写入约 3.48、17.96、4,242 MiB。Matplotlib 的预装扩展与新增写入没有补充独特模式。Django 有低写入、多后继和跨批次验证需求。Ruff 有大量新建文件、连续写入及冻结排脏。旧的 HF、C4、Xarray、PDF.js、Cython 批次不再进入当前成本矩阵。早期 Cython 基底的固定摘要仍用于制作 Ruff 的工具镜像。

### 两条短图

- Django PATR 取 `g0r2 → g1r2 → {g2r0, g2r1}`，保留旧父并核对两个后继。历史零等待记录中，`g1r2` 的 47 页里两个后继各重读 27 页，其中 25 页完整。实测时重新关联本轮文件代次和页号。
- Ruff BPO 保留无构建产物初态，取 `trunk1` 离线 Cargo 构建后立即保存，恢复后执行 `trunk2` 检查和评分再保存。重读末层的专门检查只进诊断试验。

[裁剪代码](../checkpoint/run.py)沿用原图命令、等待、工作目录、保存点和预期反馈。历史页事件来自零等待 C，当前成本回放采用录制等待。两类数据不可拼作同一页证据。

## 采样与回放如何共用执行器

[runner](runner/README.md) 负责执行真实命令、保存、父退出、派生后继和回收。`sample` 由模型逐步决定动作，`freeze` 固定动作与预期反馈，`replay` 使用这份输入运行整张图。[checkpoint](../checkpoint/README.md) 只截取其中一段并附加观测。三条路径共享同一份镜像和任务定义。

## 输入准备

有本地镜像时，冻结图回放可直接按[运行入口](../README.md)执行。第一次配环境或验证任务时，先初始化独立批次，再运行以下命令。`inputs` 会访问外部源和本地 registry，获取参考输入、核验平台摘要，必要时生成 Ruff 离线镜像。`validate` 在单独的 A 中依次验证缺陷和参考修复。

~~~bash
run="$PWD/evaluation/run.sh"
batch="/data/idax-sample-$(date +%Y%m%d-%H%M%S)-$$"
"$run" init "$batch"
"$run" inputs "$batch"
"$run" prepare "$batch" A django ruff
"$run" validate "$batch"
~~~

[输入定义](inputs.py)指定了镜像、Git 树、环境和启动断言。`localhost:15000/opt17/...` 是固定镜像名称。Ruff 初次制作还需要 [ruff_image.sh](ruff_image.sh) 指定的本地基底、编译器和依赖。镜像摘要不符时停止，禁止绕过检查。

## 如何采样

仅新增输入或策略时重新采样。须有模型调用授权和通过环境传入的 `EPCC_API_KEY`，禁止把值写进命令、配置或回执。采样器在上游 A 运行。[采样器](search.py)使用 [EPCC 配置](epcc.json)的 low 推理强度。[请求与预算检查](model_client.py)规定每次采样预算上限 2,000 万 token、4 美元和 8 个在途请求。预算是限额，实际费用看私有用量回执。

以下是三个独立选择，按需执行相应的一组。原始模型输出留在批次私有目录。`freeze` 核对输入并移除原始反馈、调用标识和响应，只保留重放必需的操作与摘要。

~~~bash
"$run" sample "$batch" django patr 4
"$run" freeze "$batch/sample/django-patr/graph.json" "$batch/frozen"
"$run" sample "$batch" django tvcache 8
"$run" freeze "$batch/sample/django-tvcache/graph.json" "$batch/frozen"
"$run" sample "$batch" ruff bpo 8
"$run" freeze "$batch/sample/ruff-bpo/graph.json" "$batch/frozen"
~~~

新图先在 A 上用 `"$run" replay "$batch" "$batch/frozen/django-patr.json" A --cap 4` 验证。按路径检查命令、返回码、反馈、评分、终验和句柄释放，失败和剪枝纳入分母。审核通过再作为新阶段输入。保留原冻结图与摘要，逐项说明新旧差异。

`tasks/` 中的 Django 题面与清单供采样使用。Ruff 使用 [search.py](search.py) 中的任务描述和 [checks.py](checks.py) 中的验收逻辑。
