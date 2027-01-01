# 执行器

[统一入口](../../run.sh)只接受六题的[固定输入](../inputs.py)。

1. [host.py](host.py) 根据执行臂和批次制备或复用镜像。[vm/target.py](vm/target.py) 选择安装及运行参数。
2. [run.py](run.py) 检查登记顺序、图、资源预算与开关。[engine.py](engine.py) 在 VM 内执行工具，保存和恢复指定版本。在线采样和离线回放共用执行路径。
3. [metrics.py](metrics.py) 对齐执行事件。[evidence.py](evidence.py) 核对工具反馈与版本来源。[audit.py](audit.py) 检查开关与交接计数。
4. [main_report.py](main_report.py) 计算整图与工具时间。[回执处理](../common/replay/receipts.py) 核对后备、服务退出和运行层释放。

三系统调度和内存限制见[回放指引](../REPLAY.md)。
