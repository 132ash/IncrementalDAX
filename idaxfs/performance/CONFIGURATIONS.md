# 配置与测试对象

当前数据来自 P20 实现 `754ece0`。OverlayBD 使用 AgentENV 的 `2998bdfe2f808479086b233bfafda6b4e66798b9` 加 FLUSH 修复，源码和构建见[对照说明](../docs/details/agentenv.md)。原始样本中的 `p20/overlaybd` 表示同轮测量组。

## 系统路径

| 对象 | 文件访问与存储路径 | 用途 |
| --- | --- | --- |
| P20 IDAX | ext4 → IDAX：共享页直接访问来源，修改进入私有池；写回经 virtio-blk／ublk 到 OverlayUpper | 评价共享访问、首次转换、写回及保留映射的封存 |
| OverlayBD | ext4 页缓存 → virtio-blk → 宿主 ublk → AgentENV OverlayBD | 在相同文件语义、持久化和负载下比较块存储路径 |

共享页直接访问称为 DAX。ublk 是 Linux 用户态块设备接口；FLUSH 是要求此前写入持久化的设备屏障。

## 当前正式样本

| 名称 | 初始状态及配置 | 样本数 | 结果回答的问题 |
| --- | --- | ---: | --- |
| P20 准备后首次写 | 预读并保留 mmap，准备全部目标池页、登记与索引；252 MiB 大页＋4 MiB 小页边界 | 3 | 资源就绪后，共享来源转为私有页的写入成本 |
| P20 私有页重复写 | 先完整写入、fsync 并读回，再计时覆盖同一批私有页 | 1 | 已激活私有页路径的成本及首次写的附加工作 |
| OverlayBD 预读后首次写 | 预读并保留 mmap，文件数据已在 guest 页缓存，计时覆盖 | 1 | 常规页缓存路径的写入、同步及资源成本 |

文件为 256 MiB，1 GiB ext4 数据盘，4 KiB 顺序 pwrite，共 65,536 次。所有对象在写入前完成共同预读；IDAX 的额外池准备单独计时。写入后立即执行 durable checkpoint，恢复后两次逐页触读，再做完整内容比较及独立镜像 e2fsck。

重复写的预写与 fsync 在写入计时前执行，其资源记录保留整个运行期间的成本。它与首次写一起用于定位状态转换成本。

## 环境

| 项目 | 当前配置 |
| --- | --- |
| 宿主 | Intel Xeon Platinum 8562Y+，128 逻辑 CPU，约 503 GiB RAM，Linux 6.19.9+ |
| guest／QEMU | Linux v6.19.9 加项目补丁，basic 配置；QEMU v8.2.2 加项目补丁 |
| CPU | 16 vCPU，绑定宿主 CPU 2、4、…、32；控制与服务使用 34、36、…、42 |
| 写线程 | guest CPU 0 |
| 内存预算 | IDAX：3 GiB 普通 RAM＋1 GiB 池窗口；OverlayBD：4 GiB RAM |
| 传输 | 两者均使用 ublk；virtio 数据盘 `cache=none` |
| 调频 | 测量 CPU 使用 performance，结束恢复原值 |
| 后台 | IDAX 共享提前写出执行者，guest 写回使用当前默认预算 |
| checkpoint | durable；IDAX 启用 `--inplace-seal --preserve-ept` |
| 计时 | 正式样本关闭逐调用探针，分配／机制／CPU 栈另测 |

池窗口是地址空间容量，实际物理驻留随准备和写入增长。内存报告同时给出准备驻留与进程观察；多实例共享量使用 PFN 并集，PFN 是物理页号。

## 统计与边界

多轮报告中位数和最小／最大值；单轮标为单轮。准备＋写入、准备至确认先在各样本内求和，再汇总。正式数据来自原始九个 P19／P20 回归样本中的五个当前版本／OverlayBD 样本。

应用暂停、请求到持久确认、写完到持久确认使用各自事件边界。写线程 CPU 单独采集；宿主进程 CPU 从 VM 启动运行统计到 guest 校验及排空，独立镜像展开随后执行。RSS 按各进程峰值记录，PSS 与去重物理占用另测。

后续完整矩阵继续使用该配置，每个系统至少三轮交替顺序，诊断结果单独保存。待补场景见[实验计划](NEXT_EXPERIMENTS.md)。
