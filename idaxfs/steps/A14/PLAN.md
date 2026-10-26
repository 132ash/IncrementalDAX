# A14 完整实现计划

> 2026-10-26 实现进度：核心存储、guest 写回、增量映射及定向验证已交付；本文件保留完整目标。实际覆盖与剩余工作以 [RESULTS.md](RESULTS.md) 为准，尚未完成全部 G1～G4。

本计划采用“OverlayBD 管理可写层与封层，DAX 直接映射只读层”的路线，按原型、文件系统接入、功能验收推进。状态见 [RESULTS.md](RESULTS.md)，用例见 [TESTING.md](TESTING.md)。

## 1. 数据路径与运行层格式

### 1.1 一页从修改到共享

~~~text
历史页：逻辑页 L → 已解析的 LayerId/文件偏移 → 共享宿主页 Q
首次写：逻辑页 L → guest 私有 folio P，本轮持续驻留
写回：  P → OverlayBD upper 的完整页槽位 S → 宿主文件缓存 H
封层：  原 upper 成为只读 OverlayBD 层，S 的 inode/偏移保持
交接：  guest 的文件映射从 P 切到 H；子实例也映射 H
~~~

P 与 H 是两个物理页。正常写回的数据传输单列；upper 封层与 DAX 接入复用 H，不再生成另一份数据正文。应用虚拟地址、fd 和 VMA 保留；修改页的 PFN 改变，未修改共享页的 PTE/GPA 保留。

普通写只更新私有 folio。后台写回和 fsync 以后仍保留该 folio，后续读写继续命中私有缓存。封层安装成功后清空旧私有集合，新一轮修改再分配私有页。

### 1.2 直接映射的格式约定

为 A14 定义可验证的运行配置，基础镜像与所有新增层都满足：

| 项目 | 约束 |
| --- | --- |
| 数据来源 | 本地、未压缩的标准 OverlayBD LSMT 层文件 |
| 映射单位 | 4 KiB；设备容量按页对齐，每个非零逻辑页来自单一完整物理页 |
| 文件位置 | payload 的起点与每个页偏移按 4 KiB 对齐；使用 OverlayBD 的层内物理偏移，包含容器头部偏移 |
| 可写层 | 优先复用 HybridReadWrite：首次分配完整页，后续覆盖同槽位；对外仍遵守 OverlayBD 格式 |
| 封层 | 原文件追加索引/trailer，持久化后转只读；数据区位置保持 |
| 空洞与清零 | 整页零用 ZERO 映射遮盖旧来源；部分清零在私有缓存形成完整页后写回 |
| 发布后 | 保持 inode、数据布局和只读状态；已有映射引用期间不替换或压缩该文件 |

所有进入 upper 的数据写回，包括 ext4 元数据/journal，按完整 4 KiB 合并。小写入在 guest 当前轮页中完成读改写，后端获得完整页。该 COW/读改写属于正常写入成本，不进入只读访问或封层的拼页路径。discard、块重用和短请求也保持这一约束；明确维护 ZERO 记录，不能用文件稀疏洞表达对 lower 的清零覆盖。

OverlayBD 现有接口支持 512 B 范围，A14 在接入层校验完整页条件，并为 upper 分配与写回增加断言；不会仅凭扩展名判断文件可直接映射。

### 1.3 基础镜像在启动前准备一次

新增导入检查与准备入口，输出可由原版 OverlayBD reader 打开的运行层：

1. 已满足约束的本地层复用原 inode 和文件范围。
2. 压缩/远端来源在运行前下载、解压；有扇区碎片的增量页在此阶段补齐完整页，输出未压缩、整页布局的 OverlayBD 层。
3. 按原有层关系准备：只转换需要调整的来源和页，未覆盖页继续引用原祖先。共享祖先的准备结果由所有实例复用，不为每个实例导出整盘副本。
4. 部分页转换的缓存键包含源身份、父视图身份和布局版本，避免相同 delta 在不同父内容上错误共享。准备以临时文件、校验和原子发布完成，中断后重试。
5. 挂载前验证 manifest 与所有可见来源；准备未完成或格式不合格时等待准备/返回明确错误，运行配置不进入解压或 composite-page 回退。

运行期直接使用规范化层作为存储来源，不同时为它再建 DAX 正文缓存。分发用压缩对象可另行保留，记录额外磁盘空间。首次导入的 CPU、I/O、耗时与空间独立报告，后续启动验证复用情况。

### 1.4 缓存与预算

guest 当前轮私有页全部驻留，含 fsync 后的干净页和本轮已经分配后失效的槽位；本轮失效项不发布为可见内容。保证 guest 内部不回收这些页，并在宿主侧验证 guest RAM 不被交换；内存预留/锁定政策、覆盖范围与成本作为运行配置记录。

宿主 upper 采用 buffered I/O，写回后 H 已在文件缓存中。仅对即将交接的范围按预算预取、触碰并临时保持驻留，INSTALL/ACK 后释放临时驻留约束。永久来源 lease 和 DAX 地址引用分别管理；历史共享页的回收与再次缺页单独验证。

分别限制私有页、写回快照缓冲、宿主预热页、DAX 窗口和 KVM slot；不为运行层全集锁页。写回交接期可能同时存在 P、H 和有界请求缓冲，报告实际峰值。预算不足先背压或拒绝新分配，预留失败发生在开始封层之前。

## 2. 把工作移出 checkpoint 暂停窗口

### 2.1 写回即记录层内位置

新增批量位置回执接口，直接复用 OverlayBD 分配/写入时已经获得的物理位置。每条记录包含：

~~~text
owner / epoch / logical_page / allocation_generation
write_sequence / upper_identity / file_offset / length / DATA-or-ZERO
~~~

upper identity 关联被持有的实际文件和 epoch，封层时一次性关联 LayerId。DATA offset 指向已完成写入的 payload；预留位置、内存写入完成和持久化完成是三种不同状态。

回执随写回完成批量传给常驻协调器，或通过有水位的有界共享队列读取；guest 块写回保持正常完成语义，DAX 控制信息走扩展通道。逻辑设备地址直接进入 OverlayBD，替换旧 upper 自行打包偏移的方式。

运行中维护本轮最新位置表和变化队列，合并同页重复记录。整页稳定槽位减少绑定变化；ZERO、discard、重新分配使 allocation_generation 变化。最终依照写回 fence 核对变化表的完整性和最新版本，避免 checkpoint 才逐页查询、打开文件或重扫 merged index。

队列满时背压；有序号缺口时从仍保留的本轮 delta 批量补取。准确重放幂等，过期回执拒绝；epoch 交接确认前保留最终变化集。协调器重启可从 OverlayBD 持久状态恢复，恢复扫描单列，不成为每次正常 checkpoint 的步骤。

### 2.2 有界异步写回与持久化

私有集合与 dirty 集合分开维护。后台按 dirty 范围合并写回，以水位/定时触发，避免每次应用写入都提交 BIO。首次完整覆盖省去 lower 读取，部分修改只在首次 COW 时构造完整页。

写回取得稳定字节与 dirty 序号：短暂保护相关 mmap 写别名、排空同页内核修改，将稳定内容放入有界请求缓冲，再释放锁和写保护。同一逻辑页的实际后端写入串行完成，跨页可并行；丢弃旧回执之外，还要保证旧 I/O 本身不会晚于新 I/O 覆盖同一槽位。mmap 再次写入通过写 fault/脏跟踪进入新序号。

REQ_PREFLUSH/FUA、fsync/msync 和同步写保持屏障顺序；成功需覆盖对应数据与恢复所需索引。运行期完成通道独立于 Python checkpoint 控制器，等待 I/O 时不持有其完成所需的 MM、fault 或设备锁。

后台可合并准备与写回，受 I/O、CPU 和缓冲预算限制；在持续重写热点页的负载下退避，报告写放大。开始 checkpoint 后关闭旧 epoch 新任务入口，冻结文件系统后排空已提交任务，再形成最终水位。

### 2.3 批量准备 DAX 范围

位置回执驱动宿主准备：按 inode 和物理连续范围归并，预留 DAX 地址、host mmap、文件引用与有界 slot，并预热交接数据。逻辑页不连续但文件槽位连续时，共用一次物理范围绑定，guest delta 仍分别描述逻辑来源。

准备中的 upper 仍可写，暂存的 mmap/GPA 布局仅由宿主持有，不能向 guest 暴露可访问的设备范围。封层持久化且全部 writer 关闭后，才批量激活只读绑定并发布 READY。位置被 ZERO/重分配覆盖时，撤销对应未发布准备；每批以 epoch、generation 和 final fence 校验。

绑定操作按有界批次发出，一次注册一个层文件，再提交范围数组；按 chunk/连续范围使用 KVM 资源，避免每页一次 QMP 或 memory slot。预留阶段处理空间不足，记录尾部未准备范围的数量、字节与激活成本。

批大小和并发度作为可测参数：原型比较每批 64/256/1024 页、1/4/16 个在途写回批，以及每次控制请求 16/64/256 个范围。选择满足内存预算、应用延迟和暂停目标的配置，日志记录实际生效值；小增量直接提交一批，避免等待凑批。

### 2.4 只切换变化页的已有映射

运行中记录私有页对应的 inode/文件页范围、已存在的映射别名及代际；在 COW、fault、mmap/fork、munmap 和 truncate 时更新索引。checkpoint 按修改页找到受影响映射，不扫描整个 superblock 或整个文件地址空间。

后台预分配 delta、引用和页表辅助对象；旧 guest 私有页在封层前继续服务。暂停后只处理仍有效的别名：

- 未修改共享 PTE/GPA 原样保留，匿名 MAP_PRIVATE 页按进程语义保留。
- 对曾建立且仍有效的修改页 PTE，按 mm/VMA/连续地址批量从私有 folio 切到只读 DAX PFN，沿用现有虚拟地址及合法保护属性。
- 使用正确的 folio/PFN、rmap、MMU notifier 和页表锁接口，批量执行必要的 TLB 同步。旧页在所有 CPU 和引用安全退出后才释放。
- 已修改但从未映射的页只更新解析项，保持正常的首次访问行为。预热目标是恢复已有映射，不遍历全 VMA 填满从未访问的区域。

安装前核验 truncate、块重用、mprotect、fork 与别名代际；确认可切换后才进入不可逆封层。长期 pin 不支持时提前拒绝，短期 pin 在有界期限内排空。INSTALL 中途失败保持暂停并可重放，全部页与解析项安装完毕后再开放新代际。

工作量按修改页 D、物理范围 R 和实际映射别名 A 计量；必须执行的页表项更新仍随 A 增长，通过批量与提前准备压低固定开销。

### 2.5 OverlayBD 自身的封层与 restack

现有 [close_seal](../../../baselines/AgentENV/storage/overlaybd/src/lsmt/file/readwrite.rs) 保留正文，但会查询整个合并索引后筛选 upper；[create_snapshot_and_restack](../../../baselines/AgentENV/storage/overlaybd/src/image/image_file.rs) 会重新打开 lower 栈。本步同时改进这两处：

- 封层索引直接从本轮 upper 的有效记录导出，保留 ZERO，处理重写/失效；运行中维护排序结构和可复用序列化批次，暂停时处理最后变化并落盘。
- 已解析只读索引常驻，以本轮 delta 更新；新 upper 复用现有已解析根，避免每轮重开全部 lower 或合并历史索引。热路径不增加逐层读取链。
- 数据层和父根以增量 manifest 持久发布；DAX 解析表是派生索引，OverlayBD 层文件与其索引决定数据内容。恢复缓存需校验版本和来源身份。
- 常驻控制进程复用打开的 catalog、层与索引；按阶段批量持久化必要记录，保持崩溃顺序。全文件摘要、压缩、上传和密集导出移出暂停路径，使用稳定对象身份完成本地发布。
- 原文件封层追加的 upper 索引与 trailer 仍需写入；按 D/R 计量其成本，避免将“异步”解释成省略必要工作。

只读层对象发布前，重开同一 inode 的只读 fd 并释放原 upper 的全部可写句柄及写任务；OverlayBD 只读封装中的旧 RW fd 也纳入交接。用 epoch 所有权记录和完成水位批量确认 writer 已退出，临时只读 mmap 保留，封层后通过直接写负例验证隔离。

## 3. 原型验证：P0～P3

### P0：基线与观测

保存 A14-before 与真实 OverlayBD 的版本、运行层、IO 模式和环境。记录正常写回、COW、封层正文复制、位置查询、全量索引遍历、绑定请求、PTE/TLB 操作和后台资源。

### P1：整页 OverlayBD 层与写回回执

先在宿主验证 HybridReadWrite 的完整页分配、重复覆盖、ZERO、回执和原文件封层。比较回执与独立 OverlayBD reader/索引解析的结果。验证压缩与扇区碎片输入在导入后逐字节一致，运行路径的解压和 composite-page 计数为零。

检查 inode/offset 在 upper→sealed 之间不变；通过已有封层接口完成，无正文导出。测量优化前后 upper 索引访问数与 lower 重开数。

### P2：异步写回、持久化与并发

原始设备接真实 OverlayBD，执行写 A→fsync→原页写 B→fsync，关闭测试映射后用独立直接 I/O 或对象范围驱逐/重读核对数据与索引。注入乱序回执、同页旧写延迟、队列满、FUA/FLUSH 错误和重启，验证最后版本与持久化水位。

验证后台准备的范围在封层前对 guest 不可达；观察临时引用、缓冲和驻留预算。转换中断可恢复且没有提前 READY。

### P3：真实 KVM 批量映射交接

两台 VM 验证 guest 私有 P→封层文件 H 的映射转换，同源封层页在父/子中对应相同 host PFN。比较的是宿主 upper 写回页与 sealed 页、以及父/子共享页；guest 原私有 PFN 允许且预期改变。

覆盖多 fd/VMA/进程、已访问与未访问区域、已有未修改共享映射。确认已有修改页映射批量切换后直接读取，旧共享映射不撤销；记录恢复后首次访问和 EPT 事件，先测量再预热。

**G1：** 完整页布局、回执正确性、重复持久化、只读发布、增量交接和跨 VM 共享均通过。随后开始 ext4 接入。

## 4. 文件系统开发：F1～F5

### F1：OverlayBD 与设备通道

接入 OverlayBD 活动层的逻辑块读写，扩展批量位置回执、fence、暂存绑定及实际状态查询；协议具有版本、owner、epoch 和 generation。实现上文 upper-only seal 与增量 restack，预创建新 upper 及交接所需资源。

### F2：驻留私有缓存与写回

保留普通 guest folio，去掉当前 upper.c 普通写/首次 mmap COW 的同步 write_page；实现 dirty 序号、整页合并、异步完成和持久化屏障。文件访问与元数据 BIO 观察同一逻辑设备视图；短写、坏用户地址、ENOSPC 和 I/O 失败不发布半初始化内容。

写回后保留本轮私有项；已干净的当前页只在后续变脏时重写。用户输入可能来自同文件 mmap，避免在持有映射切换锁时 fault 用户缓冲区。

### F3：统一读路径与准备

解析入口一次返回 PRIVATE/SHARED/ZERO 及连续范围，来源表增量更新，查找不沿历史层链。基础镜像与新层都通过 LayerId＋对齐 payload offset 映射。运行配置在准入时保证原文件可直接映射。

接入 mmap 别名跟踪、范围批处理和暂存布局。首次 COW 替换必要的旧映射；truncate、hole punch、清零和块重用更新代际。A13 的准备队列复用于导入/宿主预热与就绪管理，旧 READY 不能覆盖新的 PRIVATE 或 sealed 来源。

**G2：** 真实 ext4 的文件操作、元数据、mmap、重复 fsync、挂载重开与错误处理通过。

### F4：checkpoint 的最短依赖链

| 阶段 | 动作与完成条件 |
| --- | --- |
| RUN / STAGE | 后台写回、回执归并、索引批次、绑定布局和别名资源准备；预留新 upper 与事务资源 |
| QUIESCE | 停止应用 writer，稳定私有映射；freeze ext4 允许最后 journal/元数据写入，排空旧 epoch 队列；汇总最终修改序号 |
| FINAL FLUSH / FENCE | 完成剩余 dirty 写回和屏障，取得最终批量回执；补齐变化表、临时驻留和暂存范围，核验所有交接资源 |
| INTENT / SEAL | 持久化事务意图；原 upper 追加索引/trailer，完成数据/索引/文件/目录同步，关闭旧 writer，确认不可变层 |
| BIND / PUBLISH | 按最终 fence 批量激活只读范围，增量安装派生索引；原子发布含完整引用的 guest_pending 根 |
| INSTALL / ACK | 批量切换受影响的已有 PTE、提交 guest 解析代际与新 upper；确认没有旧 folio 引用后清空私有集合并持久记录 ack |
| RESUME / CLEANUP | thaw 的新修改进入新轮，恢复应用；异步清理无用准备和事务资源，释放临时驻留引用 |

SEAL 完成后，只读绑定激活与新 upper/派生索引准备中互不依赖的部分可以并行；PUBLISH 必须等待必要持久化与绑定完成，恢复应用必须等待 INSTALL 完成。单条数据的顺序由 fence 和事务状态明确表达。

开始调用 seal 前允许 ABORT，恢复旧 epoch 写入与脏跟踪。seal 开始后的任意错误按终止旧 upper、向前恢复处理，不能依靠 trailer 是否完整就重新放开写入。保存足够的 intent/upper 记录，使封层中断可以重放，未发布旧根始终可打开。

intent 至少保存 upper 身份、封层前数据 EOF、最终有效映射、完成水位、输出位置和新 upper 身份。恢复用它区分正文与未完成的索引/trailer 尾部，校验后重做封层；完整层已存在时复用。只读绑定、持久根和 guest 安装分别确认，不能用单个日志状态替代实际结果。

真正无变化时复用数据视图，不追加空数据层；thaw/journal 引入的变化据实计入新轮。打开后 unlink 的父文件继续有效，子实例按 ext4 orphan 规则挂载。

### F5：恢复与回收

校验控制器、OverlayBD 服务、QEMU 各自中断后的状态，以事务记录、最终 fence 和实际文件/绑定为准恢复。未完成 seal 不作为可用只读层，部分 INSTALL 保持应用暂停并重放；新 QEMU 从已持久化 OverlayBD 层和 manifest 恢复。

活动层 fsync 的成功数据和索引可独立恢复。catalog 只管理稳定来源与引用，运行回执缓存可重建。页表、VMM 范围、持久视图、临时准备各自持有引用；父退出/快照删除不影响存活子实例。后台清理只处理确认不再可达的对象。

**G3：** 原 fd/VMA 跨轮、四子实例共享/COW、异步竞争、故障重放和引用回收通过。

## 5. 实现位置与提交拆分

| 位置 | 主要改动 |
| --- | --- |
| [OverlayBD readwrite.rs](../../../baselines/AgentENV/storage/overlaybd/src/lsmt/file/readwrite.rs)、[image_file.rs](../../../baselines/AgentENV/storage/overlaybd/src/image/image_file.rs) | 完整页运行配置、位置回执、upper-only seal、增量 restack |
| [sources.rs](../../src/sources.rs)、[catalog.rs](../../src/catalog.rs)、[repository.rs](../../src/repository.rs) | 导入准入、直接文件范围、来源身份、增量 manifest 与恢复 |
| [upper.c](../../linux/idax/upper.c)、[idax.c](../../linux/idax/idax.c) | 驻留 folio、dirty 集合、异步块写回与 FLUSH/FUA |
| [checkpoint.c](../../linux/idax/checkpoint.c)、[uapi.h](../../linux/idax/uapi.h)、[Linux 补丁](../../linux/patches/) | 别名记录、范围保护、预分配、批量 PFN 交接与 TLB 同步 |
| [QEMU 设备](../../linux/qemu/idax.c)、[protocol.h](../../linux/idax/protocol.h) | 位置/fence 通道、暂存范围、只读批量激活及容量控制 |
| [checkpoint.py](../../linux/qemu/checkpoint.py)、[bindings.py](../../linux/qemu/bindings.py)、[runtime_table.py](../../linux/qemu/runtime_table.py)、[publication.py](../../linux/qemu/publication.py) | 常驻协调、异步准备、增量发布与事务重放 |
| [存储控制入口](../../src/bin/idax-control.rs)、steps/A14、[audit.sh](../../tests/audit.sh) | 新运行后端、测试入口、观测与完整验收 |

按“格式/导入与 P1 → 回执/写回与 P2 → 批量交接 P3 → F1～F3 → F4～F5 → 最终验收”拆分提交。涉及仓库内 OverlayBD 的改动独立记录来源版本并运行其回归；原实现保留为性能基线。

## 6. 完成标准

以 [TESTING.md](TESTING.md) 的 G1～G4 为准：本轮页驻留，存储结果符合 OverlayBD，运行期/封层解压和拼页为零，原文件封层与 DAX 接入额外正文复制为零，位置与索引按 delta 更新，已有映射只切换修改部分。

性能同时报告应用暂停、恢复后首次访问、后台总 CPU/I/O、写放大与峰值内存；分离正常 OverlayBD 写回/封层和新增的回执、绑定、映射、事务开销。收益由配对样本与复杂度计数验证，实际记录进入第 03 轮。
