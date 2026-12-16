# 独立批次的汇总与回收核验

[compare.py](tools/compare.py) 从四份已发布的 CSV 重新计算逐图数据，复核配对值。默认只向终端输出 Markdown。命令从仓库根目录运行。

```bash
/usr/bin/python3 -B -m evaluation.shale.analysis.tools.compare --root evaluation/shale/results/s16
/usr/bin/python3 -B -m unittest -v evaluation.shale.analysis.tools.test_compare
```

如需核对受保护的原始回执及临时文件回收，指定 `--artifacts`。等本批次结束后，用 `--out` 写入一个新目录。运行器不覆盖已有目录，不启动虚拟机，也不删除任何文件。

```bash
sudo -n /usr/bin/python3 -B -m evaluation.shale.analysis.tools.compare \
  --root evaluation/shale/results/s16 \
  --artifacts evaluation/shale/.artifacts/s16 \
  --out evaluation/shale/results/s16/details
```

- `graph_totals.csv` 逐图展示宿主 cgroup 的读写量、峰值、积分、墙钟和各阶段数据。每个物理恢复都有独立行，但生成工具按事件去重、保存与退出按切点去重。没有冻结写入证据的图保留空值。生成命令可能还执行了验证或其他构建操作。
- `differences.csv` 只对三方都已通过审计、恢复拓扑和选择摘要一致的图计算 IDAX 相对各原型的绝对节省与节省率。负值表示 IDAX 开销较高。终验与共享工具反馈另列一致性标记。
- `retention.csv` 仅在提供原始目录时生成。检查成功回执的整图值与 CSV 一致、监控序列存在、镜像零驻留、IDAX 逐切点计数留存和一次性目录回收。保留的共享只读基底、失败现场不纳入删除要求。该检查读取已保存的观测结果，不重新扫描镜像。
- `README.md` 包含逐图表与节省率。所有数据为单次观测，未估计重复测量的不确定性。

原型保存包含后继再次保存前的 RAM 起始文件复制、预复制与末轮暂停，退出包含索引构建。预复制与末轮相加未覆盖起始文件复制。IDAX 的冻结、封层与交接均属于保存。表格单列停留、退出和恢复，不把可能并发的阶段之和当作整图时间。两条原型的控制进程在 cgroup 内，IDAX 的外部控制程序在服务组外。宿主读写量包含 RAM 快照等活动，不能直接当作应用的文件访问量。
