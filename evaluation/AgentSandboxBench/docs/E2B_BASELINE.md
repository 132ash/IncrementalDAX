# 用 E2B 运行统一评测

E2B 是外部 MicroVM 对照组，须显式指定 `--backends e2b`。默认后端列表和同栈 guest 内核校验不变。混跑时，target 须同时提供同栈的 `kernel_profile` 和独立的 `e2b` 配置。

在 cpu-15 上，模板清单位于 `/data/yyxie/e2b-work/templates-manifest.json`。每个任务须有对应的源摘要、内存大小、基础提交、镜像环境变量和 build ID；由基础模板的只读层和可写快照共同支持恢复。沙箱工具执行不继承宿主代理。编译本地 gRPC 客户端时使用阶段 1 固定的 E2B Go 工作区：

```bash
W=/data/yyxie/e2b-work
source "$W/env.sh"
cd /data/yyxie/e2b-infra
/data/yyxie/toolchains/go/bin/go build -o "$W/bin/e2b-rpc" \
  /data/yyxie/IncrementalDAX/evaluation/AgentSandboxBench/scripts/e2b_rpc.go
```

从 IncrementalDAX 根目录启动一例（输出使用新目录；失败保留，不覆盖重试）：

```bash
bash evaluation/AgentSandboxBench/scripts/use-platform.sh evaluation --execute \
  --backends e2b --workloads pydata__xarray-6992 --rollouts bpo-tree \
  --rounds 1 --think-time none --monitor-profile calibrated \
  --target "$W/phase2a/target.json" --inputs-map "$W/phase2a/inputs.json" \
  --output "$W/runs/example-xarray-bpo"
```

`calibrated` 在里程碑短暂停住当前 VMM，取 VMM 可读驻留映射的宿主 PFN 并集。orchestrator 的 PSS 单列，不并入该并集；没有与该内核匹配的 guest 普查助手，因此文件缓存 PFN 指标为空。100 ms cgroup 采样覆盖服务和全部 VMM，不等同于共享页去重计数。
