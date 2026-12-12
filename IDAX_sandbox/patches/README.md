# 集成补丁顺序

上游构建只使用[来源锁](../config/sources.lock.json)中的原始源码和配套 KVM 资产。集成构建先应用一次 [AgentENV 存储补丁](../../idaxfs/dependencies/agentenv.patch)，再由 `scripts/apply-*.py` 生成共用的 B/C 集成树。运行 `bash IDAX_sandbox/scripts/build.sh --flavor all` 可以从仓库根目录顺序完成两套构建。

本目录的 `guest-discovery.patch`、`firecracker.patch`、`storage.patch` 和 `agentenv.patch` 便于审查生成差异。构建实际生成的差异在 `build/integrated/patches/`。新增模块由脚本从 `src/` 复制。重复应用生成的补丁会与脚本冲突。

`agentenv-native-input.patch` 仅供追溯历史 M1 基线 `29360d3d8bbecaef69ace0d0077cb59b94fb0f15`。新构建直接使用完整存储补丁。
