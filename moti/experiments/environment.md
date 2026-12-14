# 历史动机实验环境

[实验索引](README.md)列出了三组历史回归。新测量走 [AgentSandboxBench 的冻结事件入口](../../evaluation/rollout/README.md)。以下依赖仅用于历史实验。

## TrEnv-X

从项目外指定一个独立检出。脚本会在构建与启动前读取该目录的 Git 提交，将绝对的 envd 路径写入临时配置。三个实验共用同一份[来源检查](lib/trenv_source.py)。

```bash
git clone https://github.com/132ash/TrEnv-X_forked.git /path/to/TrEnv-X
git -C /path/to/TrEnv-X checkout --detach 53041d8c924514fca27e363cce7f5af8079267ce
export TRENVX_ROOT=/path/to/TrEnv-X
python3 moti/experiments/lib/trenv_source.py
bash moti/experiments/run.sh --dry-run trenvx prettier-6604-rl-fork setup
```

使用 hybridfs 环境。部署前按各实验的 config.env 检查 KVM、sudo、Go、Rust、Docker、Cloud Hypervisor 和数据卷。Exp1 使用共享基础文件层，Exp2 在独立上层继续写入，Exp3 封存私有 upper 后由模板恢复，详见 [Exp3 生命周期和限制](exp3-RL-fork/README.md)。同机运行前先排除其他实验对内存和 CPU 计量的干扰。

## AgentENV

历史回放使用已有的 AgentENV 服务，见 [Exp1 部署步骤](exp1-single-app-smoke/systems/agentenv/DEPLOYMENT.md)、[Exp2](exp2-multi-rounds/README.md) 和 [Exp3](exp3-RL-fork/README.md)。历史结果与新上游构建分开解释。使用固定任务输入和操作序列，核对各分支终态、执行记录、清理状态与[结果摘要](../results/README.md)。
