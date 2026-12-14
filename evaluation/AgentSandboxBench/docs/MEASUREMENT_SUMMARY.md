# 七个沙箱：暂停点核对和完整任务曲线

**暂停点回答“这些页现在是否驻留”；任务曲线回答“一个沙箱在什么时候变大”。** 前者核对宿主物理页，后者同时保留每个 VMM 的比例驻留量（PSS）与动作后缓存核对点。两者的时间和覆盖范围不同。

## 同一快照连续五批：最慢批余 40.747 ms

七个独立进程从 VMM 页表、RAM 直接后备、快照下层和设备服务核对物理页，父进程按物理页号去重。派发到批结果可用依次为 **924.777、919.763、924.685、959.253、932.740 ms**。中位 924.777 ms；最慢批离一秒余 40.747 ms。每批去重 168,832–172,364 页。探针挂载约 10 秒，在计时窗外；恢复、导出也不计入。这不是持续一秒采样的保证。

## Prettier #6604：189 个动作后都有对应点

一次完整冷启动 GRPO 的七支各有 29、21、21、21、32、32、33 个动作；均与补丁和官方参考匹配。每支有 650–652 个 PSS 点，中位间隔约 100 ms；缓存点与本支最近 PSS 的读取起点最多相差 55.622 ms，不在两点间插值构造峰值。完整测量开关对照中，开启测量的用时中位多 18.847 秒（39.7%），所以这套逐动作核对适合校准，不等同于无扰动监控。

归档中的曲线、动作身份及采样窗口位于 `docs/records/grpo-per-action-20261121/fixed/`。如有[原独立仓库](adapt/PROVENANCE.md)的 Git 归档，将 `ASB_GIT_DIR` 指向其 Git 元数据目录，再提取原图。

```bash
git --git-dir="${ASB_GIT_DIR:?}" show archive/research-log-202612:docs/records/grpo-per-action-20261121/fixed/curves.png > /tmp/asb-grpo-curves.png
```

## 同一次运行内分别拆分宿主与 guest

| 视角 | 各支动作后实测峰值的构成 |
|---|---|
| 宿主 VMM | PSS 峰值 576.63–848.92 MiB，其中核对过槽位的 KVM Guest RAM 占 **99.80%–99.86%**；程序、库、堆栈等非槽映射合计 1.16–1.17 MiB。 |
| guest | 在各支自己的已用内存峰值（MemTotal − MemFree）处，**Cached + Buffers 占 58.8%–61.8%**。这不是宿主 PSS 中 page cache 的比例。 |

高水位残留在 late_3 尤为清楚：末步 guest 已用已降至 **181.77 MiB**，同一动作点宿主 PSS 仍为 **848.92 MiB**。不能把两者之差命名为缓存，也不能把宿主峰和 guest 峰假定为同一动作。

**原始出处。** 五批计时见归档 `docs/records/repaired-five-speed-20261121/REPORT.md`，测量开销见 `seven-peak-report-20261121/REPORT.md`（同一父目录）。同次分解在单独的研究分支 `study/grpo-pss-meminfo-breakdown-20261125`，路径为 `docs/records/grpo-pss-meminfo-breakdown-20261125/REPORT.md` 与同目录 `breakdown.csv`。
