# AgentSandboxBench 来源

本目录由原独立仓库纳入 IncrementalDAX `sandbox` 分支，保留导入时的工作区改动（M1–M6 平台及本阶段实机修复）。原 `.git` 移至本机被忽略的 `.artifacts/kernel-check/repository-history.git`；本目录按普通源文件跟踪。

- 导入前 HEAD：`015c936a0baf00258a4ed77f41214351849338a9`。
- 外部工作负载来源：`d0987e6f0d1f326989bb13a5691cbe9d0cbf810c`，通过 `143f449` 合入。
- 保护 tag：`backup/pre-consolidation-main a25b90aae5d8ede3b3053bfb9f35274c5afec90e`。

最近 15 个提交：

```text
015c936 docs: record verified host kernel as persistent default
ce51cc3 docs: record physical host kernel A.4 acceptance
4ffaa91 docs: record consolidated platform and kernel A.3 handoff
003583c refactor: prune legacy experiments and enforce repository hygiene
143f449 feat: cherry-pick five external workloads and C light sampler onto main
a25b90a release: retain the offline platform and publish measured cache-control results
dc93a79 保留九个候选脚本，归档引用审计并建立可重建的脚本索引
9d9e1e5 Merge branch 'study/grpo-per-action-20261121' into integration/20261122
6d9609c Merge branch 'docs/seven-peak-brief' into integration/20261122
c298993 Merge branch 'study/working-set-variance-20261121' into integration/20261122
6fdf527 Merge branch 'study/page-count-divergence-20261121' into integration/20261122
bb708c1 Merge branch 'study/first-frame-opt-20261121' into integration/20261122
dc18c9c Merge branch 'study/margin-sensitivity-20261121' into integration/20261122
b7886fa Merge branch 'study/repaired-five-speed' into integration/20261122
6c119dd Merge branch 'study/provider-live-three' into integration/20261122
```
