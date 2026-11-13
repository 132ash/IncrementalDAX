# 实验工具

执行命令见[TESTING.md](../TESTING.md)。默认只运行Prettier的1/4 VM关键对照，两个系统各3轮计时和3轮内存。

| 脚本 | 职责 |
| --- | --- |
| run.py、session.py、guest.py | 配对工作区运行、VM与checkpoint适配、guest命令 |
| workloads.py、prepare.py | 固定负载、共用输入和逐字节参考 |
| native_e1.py、native_guest.py | 原生 P1 配对 IO、双队列同步重开及运行目录清理 |
| focused.py、focused_guest.py、io_probe.c | IO/fsync、mmap别名、16代生命周期 |
| memory.py | 阶段边界的PSS、backing驻留及物理页去重 |
| report.py、breakdown.py | 逐轮统计和启动/checkpoint/内存分解 |
| sample.py | 每组独立控制进程入口 |
| runtime.py | 测量记录写入与实验运行目录释放 |
| tests/ | 配对统计、计划和内存计算校验 |

`fixtures/` 的固定输入位于脚本目录之外。运行器复用 `benchmarks/support`、`tests/guest/shared` 和 `linux/qemu` 的现有接口。存储输入中的 `normalized/manifest.json` 是当前镜像视图描述，由fixture工具生成并由Session读取。
