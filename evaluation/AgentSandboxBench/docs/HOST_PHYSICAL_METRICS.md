# 宿主物理内存：先定范围，再比较

| 要回答的问题 | 读数 | 不包含或不能说明什么 |
|---|---|---|
| 整组用了多少内存？ | 同一 cgroup 的 `memory.current`；`memory.stat:file` 单列文件类记账 | file 包含 tmpfs/shmem，已在 current 中。不能把整组 file 除以实例数充当逐沙箱缓存。 |
| 一个 VMM 的映射驻留多少？ | 以沙箱 ID、PID、进程启动时间和 cgroup 绑定 `smaps_rollup:Pss`。PSS 按共享映射比例分摊；RSS 不分摊。 | 不含全部后端进程。Shared/Private 是映射统计；RSS − PSS 不是写时复制节省量。 |
| 指定文件在宿主驻留多少？ | 普通文件用 mincore，按设备号和 inode 去重；块设备用 cachestat 的 nr_cache × 页大小，按设备去重。 | 检查查询权限，记录身份和读窗。对象范围之外未知；累计淘汰量和文件长度都不是当前驻留。 |
| 多支映射是否真指向同一物理页？ | 核对 guest 页身份、VMM Guest RAM 槽位与宿主页表；同一宿主物理页帧号（PFN）在观测集合内只数一次。 | 页号可能复用；未确认页单列。退出所有被测映射不等于已进入宿主空闲链表。 |

guest 的 `Active(file) + Inactive(file)`、`Cached`、`MemTotal − MemFree` 是三种不同读数。它们描述 guest 的管理视角，不与宿主 PSS 相加或相减。Swap 单列；范围缺失记未知，不补零。

各实例记录实际读取的起止时刻。暂停时刻的确认页数是该点的驻留下界；同周期触发的异步读数不叫严格同刻。只在同一窗口、同一范围内比较峰值和积分，明确缺口、共享去重、探针耗时以及业务暂停代价。实际例子见[构建与测量入口](../../setup/README.md)。
