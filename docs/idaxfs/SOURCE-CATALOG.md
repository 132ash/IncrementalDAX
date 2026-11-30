# 来源清单与启动

清单回答“某个文件偏移当前来自哪个封存层”。例如 A 提供文件的三页，B 覆盖第 1 页，C 覆盖第 2 页，C 的清单依次指向 A 第 0 页、B 第 1 页、C 第 2 页。文件内容留在原封存层，访问通过清单找到最新可见范围。

## 1. 镜像准备与运行时加载

镜像封存后，先获取文件 inode、代次、大小、FIEMAP 和训练范围，再用封存来源索引完成一次来源解析。编译器输出 `base.prepared`，同时逐字段比较旧解析结果，并按文件逻辑范围直接比较原镜像与来源文件的正文。

启动打开只读产物，检查格式和策略，核对每个封存层的 UUID、大小及 header/trailer 原始字节，然后打开本机来源 FD、绑定虚拟范围、发布文件记录和训练登记范围。来源坐标在加载时关联到本次 VM 的 binding 和 aperture。

文件内容、训练输入、封存层顺序或共享策略变化时重新编译。`artifact_generation` 是随机生成的产物代次；来源身份使用封存层自身的 UUID 和元数据。文件复制和挂载路径变化保留该身份，运行时 device/inode 从打开的 FD 获取。

## 2. 磁盘容器

所有整数使用小端序。容器头为 `<8sIIQQ>`，共 32 字节。

| 字段 | 含义 |
| --- | --- |
| magic | `IDAXPRE1` |
| version / flags | `1 / 0` |
| metadata_bytes | 后续 JSON 元数据字节数，最大 16 MiB |
| base_bytes | 紧凑基础区字节数 |

容器长度必须等于 `32 + metadata_bytes + base_bytes`，整个文件最大 1 GiB，文件模式为只读。元数据包含镜像逻辑大小、产物代次、策略、来源表、来源窗口、文件数、批次索引、训练 inode、训练小节、密度范围、共享小节引用数和初始空记录数量。

来源表逐层保存文件大小、LSMT UUID、390 字节 header 和 trailer 的原始字节表示。来源窗口为 `[source_ordinal, file_offset, length]`。最终配置对每个封存层建立一个虚拟范围；范围覆盖该层所有合格文件页所在的区间。实际共享页和训练登记范围由文件 extent 与训练小节表确定。

基础区沿用 `IDAXCAT1` 紧凑布局：

- 头部 `<8sQQ>`：magic、版本 `1`、相对于基础区的索引偏移。
- 文件记录 `<4Q>`：inode、文件代次、文件大小、extent 数。
- extent `<5Q>`：文件逻辑偏移、来源文件偏移、长度、来源窗口序号、窗口代次 `1`。
- 尾部索引 `<QQ>`：按 inode 严格递增排列的 inode 与记录偏移。

加载器检查头部、索引连续性、完整记录边界、批次一致性、页对齐、文件范围、来源范围和代次。基础区通过只读 mmap 保存；索引和记录在原映射中查询。实例只保留运行时坐标、训练/范围状态及本代变化的紧凑增量。

## 3. 二进制发布

控制通道先发送 `catalog-load` 命令和负载长度，再发送 `CATALOG` 二进制帧。每帧最多 8,192 条文件记录、2 MiB 记录数据和 1,024 个来源窗口。

帧头 `<8s4I>` 包含 `IDAXRPC1`、版本 `1`、记录数、窗口数和记录数据字节数。每个窗口使用 `<5Q>` 保存运行时 binding、binding 代次、aperture 起点、来源文件起点和长度。后续记录数据直接取自只读基础区。

guest 先验证整帧，再在有界缓冲内换算 extent 坐标，构造记录指针数组并调用现有 `0xc0204931` 发布 ioctl。内核 ABI 沿用现有实现。训练登记使用一次小规模 seed 发布，文件记录使用二进制批次；最终应用输入共两次发布往返。

## 4. 初始普通状态与增量

初始无共享范围的文件使用默认普通路径。训练小文件继续保留共享记录。文件变大、截短、删除、重建或来源变化后，checkpoint 读取本代变化并发布明确的新记录；空 extent 增量覆盖旧范围。

`PreparedRecords` 的查询顺序为本代增量、只读基础区。fork 共享基础映射和来源坐标，复制小规模增量表。`save_prepared_state` 保存基础路径、产物代次、策略、运行时坐标、增量及范围状态；`restore_prepared_state` 重新验证基础产物并恢复控制器状态。三代生命周期测试从磁盘分别恢复 B/C 控制器状态和完整 VM。

## 5. 离线命令

以下命令在 `incremental-dax` 中执行。`base-manifest.json` 来自冻结文件系统上的 `catalog-layouts`；主矩阵的该文件可直接复用。产物输出使用新路径。

```bash
python3 performance/scripts/startup_catalog.py compile \
  --manifest performance/data/20261129-startup-preparation/final/app/app/base-manifest.json \
  --raw build/memory-layout-files/base.ext4 \
  --packed build/memory-layout-files/packed \
  --output build/startup-app/base.prepared

python3 performance/scripts/startup_catalog.py inspect \
  --raw build/memory-layout-files/base.ext4 \
  --packed build/memory-layout-files/packed \
  --output build/startup-app/base.prepared
```

默认参数为 512 KiB 小文件阈值、训练范围登记、自适应来源策略、64 KiB 提示、策略缓存、按封存层合并虚拟绑定和初始空记录缺省。`--keep-empty` 与 `--source-bindings windows` 保留对应开发对照。

`memory_fixture.py` 支持通过 `--catalog`、`--manifest` 将产物放入应用 fixture，通过 `--output` 指定新磁盘路径。`demand_fanout.py` 自动复用 fixture 中的 `base-manifest.json` 和 `base.prepared`。启动样本仍逐次清除清单与正文缓存，并保存驻留核对。

主要实现：[prepared_catalog.py](../linux/qemu/prepared_catalog.py)、[native_catalog.py](../linux/qemu/native_catalog.py)、[catalog_wire.py](../benchmarks/support/catalog_wire.py)、[demand_catalog_guest.py](../performance/scripts/demand_catalog_guest.py)。

## 6. 当前规模与取舍

Xarray 输入有 50,360 个路径、34,280 个独立 inode。最终策略保留 2,142 条共享记录，32,138 条初始普通记录由默认普通路径表达。只读产物为 243,355 B，其中索引 34,272 B；每个 VM 保存运行时关联和小规模变化记录。

启动时按封存层合并虚拟绑定，应用输入从 183 个绑定降为 1 个；训练小节的设备描述覆盖保持一致。发布由 134 次 JSON 往返减为一次训练范围登记、一次二进制记录发布。初始设备描述为 5.844 MiB，工具结束后为 7.250 MiB。

完整共享初始化从 1126.311 ms 降至 112.838 ms。离线目录发现/FIEMAP 为 29.796 s，编译 300.121 ms，直接字节核验 19.761 s；这些成本在一份镜像准备时支付，可供多次启动复用。完整数据见[性能总结](../performance/RESULTS.md)。

当前变化记录按 inode 的最小/最大修改位置保存，checkpoint 查询变化 inode 的布局并在冻结期间发布。进一步缩小到离散修改区间、解冻后完成来源解析，可以继续减少暂停。
