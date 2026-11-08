# 内存计量

内存实验分别观察目标池、文件数据共享、元数据和进程整体驻留。当前 P20 已有准备成本及进程 RSS 数据，见[内存结果](../../performance/details/MEMORY.md)；完整多实例采集见[后续实验](../../performance/NEXT_EXPERIMENTS.md)。

## 指标定义

| 指标 | 获取方法与意义 |
| --- | --- |
| 池驻留 | tmpfs 池实际占用，表示已承载的目标页 |
| 描述符与登记 | 对象数乘结构大小，表示页状态及文件关联元数据 |
| 文件映射唯一页 | guest 页号经 QEMU 转换为宿主 PFN，跨 VM 去重 |
| 层文件缓存 | 对 lower／upper／索引文件执行 mincore，采集已驻留页的 PFN |
| RSS | 进程当前映射的驻留内存，共享页在各映射进程中分别计数 |
| PSS | 按映射者数量分摊共享页后的进程内存 |

PFN 是物理页号，guest 页号到宿主地址的转换由 QEMU 提供。`mincore` 查询页面是否驻留。lower 是只读来源，upper 是本代写回目标。

**唯一缓存占用**取“文件映射 PFN ∪ 宿主层文件 PFN ∪ 池文件 PFN”的并集，乘以 4 KiB。共享 DAX 页在多个集合中出现时计一次。分别列出各集合大小、交集和并集，PSS／RSS 单独展示运行环境及服务开销。

## 采集流程

1. 创建相同镜像，多个实例共用同一只读层，各自拥有 upper 和目标池。
2. 同步并对层文件执行 `fadvise(DONTNEED)`，清理镜像制作带来的缓存驻留。
3. 逐个启动 1 台、4 台 VM，完整读取 64 MiB 文件并保留 mmap。
4. 让每台 VM 修改相同位置的 4 MiB，fsync 后再次采集；池路径继续观察封存和下一代覆盖。
5. 保存 guest 文件驻留、宿主 PFN、池、层文件与进程 PSS，核对私有内容和剩余共享页。

QEMU 使用 `mem-merge=off`，同时记录 KSM 状态。KSM 是内核合并相同匿名页的功能。页级标志、系统 KSM 计数和 smaps 的 KSM 数据一起保留，共享占用按实际 PFN 集合计算。

`benchmarks/memory.py --inplace-seal` 的内存预算为 IDAX 每 VM 768 MiB 普通 RAM＋256 MiB 池窗口，OverlayBD 每 VM 1 GiB RAM；该脚本的文件工作集为 64 MiB。P20 写入实验另用 3 GiB RAM＋1 GiB 池窗口及 256 MiB 文件，两组分别报告。

原始 `*-pages.json.gz` 保存页级观察，`summary.json` 保存集合大小、PSS、共享标志及验证结果。代码：[memory.py](../../benchmarks/memory.py)、[host_pages.py](../../benchmarks/host_pages.py)、[resident_files.py](../../benchmarks/resident_files.py)。
