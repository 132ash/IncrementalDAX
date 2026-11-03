# 实际内存计量

内存实验让 1 台、4 台 VM 读取同一个 64 MiB 文件，再让每台 VM 独立覆盖其中相同的 4 MiB 范围并 fsync。两种系统均使用 4 vCPU、1 GiB RAM 的 guest，相同内核、文件系统镜像和数据，QEMU 设置 `mem-merge=off`。

backing 指供文件系统读取和写回的宿主层文件，其中 lower 为只读来源，upper 为实例私有写入层。

## 三种指标

| 指标 | 获取方法与含义 |
| --- | --- |
| 文件映射的唯一物理页 | guest `pagemap` 得到 GFN，经 QEMU 转成宿主地址，再读取宿主 `pagemap` 的 PFN，跨 VM 去重 |
| 宿主 backing 页缓存 | 对实际 lower/upper/index 文件执行 `mincore`，只为已驻留页建立观察映射，记录 PFN 并去重 |
| 同一运行阶段的 PSS | 各 QEMU 和后端进程的 `smaps_rollup`；共享页按映射者数量分摊 |

GFN 是 guest 物理页编号，PFN 是宿主物理页编号。`mincore` 查询页面当前是否驻留内存。PSS 是按比例分摊共享页后的进程内存；RSS 则在每个映射进程中完整计算共享页。

**唯一缓存占用**取“文件映射 PFN 集合 ∪ backing 文件驻留 PFN 集合”的大小。DAX 文件映射和宿主 lower 页缓存会重合，集合运算只计一次。AgentENV 的 guest 文件页与宿主 lower 页缓存分别记录。backing 统计包含实验层文件的数据和索引；进程 PSS 另外展示 VM 运行环境与后端开销。

## 采集流程

1. 生成相同镜像，Incremental DAX 的四个 VM 引用同一层文件；AgentENV 的四个私有 upper 共用同一 lower。
2. 同步并逐文件 `fadvise(DONTNEED)`，移除 fixture 制作带来的缓存驻留。
3. guest 完整校验数据，保留文件 mmap；记录实际驻留页。
4. 每个 guest 物理地址逐个由 QEMU 翻译，读取宿主 PFN、文件身份和 KSM 标记。
5. 采集全部 backing 驻留页与进程 PSS；四 VM 写入后重复采集，并校验各实例内容。

KSM 是 Linux 对相同匿名页面的合并功能；记录中保留每页实际 KSM 标记。内存结果使用 PFN 实测去重。原始页级记录保存在[最终测量归档](../../performance/12-checkpoint-fsync/evidence/measurements.tar.xz)的 `memory/pages.json.gz`；旧基线保存在同目录 `baseline.tar.xz`。

代码：[memory.py](../../benchmarks/memory.py)、[memory_guest.py](../../benchmarks/memory_guest.py)、[host_pages.py](../../benchmarks/host_pages.py)、[resident_files.py](../../benchmarks/resident_files.py)。
