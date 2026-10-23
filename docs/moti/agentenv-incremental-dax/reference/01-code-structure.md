# 1. AgentENV 的代码结构与关键调用链

目标与实验边界见 [目录说明](../README.md)。本篇只描述现有 AgentENV；新的文件系统先独立实现，完成后再使用这里的沙箱接入点。下文路径均相对于 `baselines/AgentENV`；链接指向实际源码。

这里的 guest 指虚拟机内部，host 指运行虚拟机的宿主机；upper 指当前可写层，lower 指已经不可变的只读层。snapshot 是保存某个时点的状态，restore 是从它恢复，fork 是从同一个状态派生可独立写入的实例。初始镜像和后续封存层在新设计中都属于 lower。

## 1.1 总体结构

AgentENV 是 Rust workspace，主服务负责单节点沙箱管理，另有独立 Go 控制面。独立文件系统阶段优先阅读 `storage`；文件系统完成后，再处理它与 `src/sandbox` 的交界。

三个主要组件可以这样理解：OverlayBD 把多个数据层组织成一个逻辑磁盘；ublk 把用户态处理的存储请求呈现为宿主块设备；Firecracker 把设备提供给 VM，并保存、恢复 VM 状态。C/R 是 checkpoint/restore，即保存与恢复。

| 目录 / 入口 | 实际职责 | 与本项目的关系 |
| --- | --- | --- |
| [Cargo.toml](../../../baselines/AgentENV/Cargo.toml)、[src/bin/server.rs](../../../baselines/AgentENV/src/bin/server.rs) | workspace 定义；配置、运行依赖、ublk manager、snapshot manager、orchestrator 和 API 的组装 | 确认组件边界及启动顺序 |
| [src/api/impls/sandbox.rs](../../../baselines/AgentENV/src/api/impls/sandbox.rs)、[crates/aenv](../../../baselines/AgentENV/crates/aenv) | HTTP 生命周期接口与 CLI；API 同时协调 capture 和持久发布 | 保留外部 snapshot/fork 使用方式 |
| [src/orchestrator/service.rs](../../../baselines/AgentENV/src/orchestrator/service.rs) | create、pause、resume、snapshot、fork、delete 状态机；失败回滚、超时、资源归属 | 纳入新失败类型与资源存活关系 |
| [src/sandbox/backend.rs](../../../baselines/AgentENV/src/sandbox/backend.rs) | `SandboxBackend`、不透明的 paused/captured state、`SandboxCaptureError` | 上层无需理解 DAX 映射细节 |
| [src/sandbox/firecracker](../../../baselines/AgentENV/src/sandbox/firecracker) | VM 启动、设备配置、暂停与恢复；内存与磁盘快照配对 | 主要集成位置 |
| [src/sandbox/ublk](../../../baselines/AgentENV/src/sandbox/ublk) | runtime image 配置、daemon client 封装、共享 memory ublk 设备 | 保留 block 写路径；参考共享对象的引用管理 |
| [storage/ublk-daemon](../../../baselines/AgentENV/storage/ublk-daemon)、[storage/ublk](../../../baselines/AgentENV/storage/ublk) | 单 daemon 管理设备、池化与 restack RPC；ublk 队列将请求交给 `OverlaybdTarget` | upper 封层事件来源 |
| [storage/overlaybd](../../../baselines/AgentENV/storage/overlaybd) | Rust 实现的分层块映像：LSMT 索引、读写 upper、封层、压缩、远程读取 | 复用连续区间查找和封层，为统一只读层提供输入 |
| [src/image](../../../baselines/AgentENV/src/image)、[src/template](../../../baselines/AgentENV/src/template) | OCI 镜像解析/转换、缓存；执行 RUN/ENV/WORKDIR 等步骤构建 snapshot | 将已有镜像层送入统一只读层接口 |
| [src/snapshot](../../../baselines/AgentENV/src/snapshot) | 已提交快照模型、POSIX/OSS repository、runtime resolver、artifact lease | 保存文件系统视图、重建本机映射、回收无引用的数据 |
| [tools-image/init](../../../baselines/AgentENV/tools-image/init)、[tools-image/pivot-init](../../../baselines/AgentENV/tools-image/pivot-init) | guest 启动挂载、切根、envd supervisor | 加载新 guest 文件系统/驱动与挂载方式 |
| [thirdparty/firecracker-client](../../../baselines/AgentENV/thirdparty/firecracker-client)、[thirdparty/envd](../../../baselines/AgentENV/thirdparty/envd) | Firecracker API 生成客户端；envd 通信封装 | 不是 Firecracker VMM 或 envd server 的完整源码 |
| [src/cfg.rs](../../../baselines/AgentENV/src/cfg.rs)、[config](../../../baselines/AgentENV/config) | 运行配置、依赖版本、设备及缓存策略 | 增加文件系统和共享映射配置 |
| [services](../../../baselines/AgentENV/services)、[src/p2p](../../../baselines/AgentENV/src/p2p) | Go gateway/scheduler；可选节点间 artifact 传输 | 单节点机制验证阶段无需修改 |
| [tests](../../../baselines/AgentENV/tests)、[crates/benchmarks](../../../baselines/AgentENV/crates/benchmarks) | VM 集成测试、生命周期测试、snapshot/ublk benchmark | 扩展测试及性能基线 |

`storage/uffd-core` 保留了另一套 memory restore 代码，但未列入当前 workspace；当前主恢复路径使用 file-backed memory，不应从 UFFD 旧实现开始改。

## 1.2 先分清三种“层”

AgentENV 的 **OverlayBD layer 是块设备映像的增量**，不是 guest OverlayFS 的文件目录层。guest 当前把整条块层链看成一个可写文件系统。TrEnv-X 实验中的 OverlayFS upper 归档不能直接套用到这里。

内存快照也使用 OverlayBD，但地址是 **guest RAM 快照偏移**，不等于 rootfs 的逻辑块地址，更不等于文件偏移。两者不能使用同一张含义不明的地址对应表。后文所说的 extent，只是“一段连续地址区间”；详细示例见 [概念与地址转换](../design/02-change-points.md#22-先解释几个概念)。

```mermaid
flowchart TB
    App[Guest 应用] --> FS[Guest 文件系统]
    FS --> PC[Guest page cache]
    PC -->|miss / writeback| VB[virtio-blk /dev/vdb]
    VB --> UB[Host rootfs ublk]
    UB --> OBD[OverlayBD upper + merged lower index]
    OBD --> Layers[本地层 / 压缩层 / 远程层]
    MS[OverlayBD memory snapshot 层] --> MU[同一快照共享的 memory ublk]
    MU --> FB[Firecracker File memory backend]
    FB --> RAM[Guest RAM 的私有 COW 映射]
    RAM -.包含.-> PC
```

普通文件的 `read()` 仍需将内容传给应用缓冲区。DAX 的目标是去掉额外的 guest 文件数据 page cache；不是承诺消除一切复制、metadata 缓存或用户匿名内存。

## 1.3 从镜像到运行实例

冷启动的主要路径是：

```text
API / TemplateBuilder
  → ImageResolver
  → FirecrackerSandboxFactory / FirecrackerSandbox
  → start_fresh()
  → create_overlaybd_runtime_device()
  → configure_microvm() → Firecracker start
  → guest /init → pivot-init → envd ready
```

[oci_image.rs](../../../baselines/AgentENV/src/image/oci_image.rs) 区分普通 OCI tar 层与 OverlayBD-native 层：前者下载并转换为本地 commit；后者可生成远程引用，运行时按需读取。增量 DAX 因而必须处理“不可变但尚未在本地成为可映射页”的情况。

[sandbox.rs](../../../baselines/AgentENV/src/sandbox/firecracker/sandbox.rs) 的 `start_fresh()` / `configure_microvm()` 配置：

- `/dev/vda`：共享、只读的 tools ext4，作为启动 root，包含 `/init` 和工具。
- `/dev/vdb`：用户 rootfs，宿主路径为每实例创建的 OverlayBD ublk，默认可写。
- `/dev/vdc...`：extra drives 及预留 volume slots。

[tools-image/init](../../../baselines/AgentENV/tools-image/init) 实际执行 `mount -o rw /dev/vdb /mnt/user` 后 `pivot_root`。因此“tools drive 是只读的”并不意味着用户 rootfs 已经走 DAX。当前默认 upper 格式为 [hybridLogStructured](../../../baselines/AgentENV/config/default.toml)，不能仅按纯 append-only upper 假设设计新增逻辑。

## 1.4 文件读写在 storage 中怎样执行

[OverlaybdTarget](../../../baselines/AgentENV/storage/ublk/src/impls/overlaybd_target.rs) 将 ublk 请求交给 [ImageFile](../../../baselines/AgentENV/storage/overlaybd/src/image/image_file.rs)，再进入 `LSMTFile` / `LSMTReadOnlyFile`。底层的 [VirtualFile](../../../baselines/AgentENV/storage/overlaybd/src/io/virtual_file.rs) 是异步字节读写抽象，不提供“返回可 mmap 文件及页偏移”的通用接口。

[lsmt/index.rs](../../../baselines/AgentENV/storage/overlaybd/src/lsmt/index.rs) 中 `SegmentMapping` 的关键字段是：

| 字段 | 含义 |
| --- | --- |
| `offset`, `length` | 虚拟块区间，以 512 B 为单位 |
| `moffset` | 对应 layer 内偏移，以 512 B 为单位 |
| `tag` | 本次层栈内的 layer 编号；重新排列层栈后可能改变，不能直接用作共享数据身份 |
| `zeroed` | 显式零区间，必须覆盖更老层的数据 |

**lower 查询已经做过索引合并。** [stack.rs](../../../baselines/AgentENV/storage/overlaybd/src/lsmt/file/stack.rs) 的 `open_files_ro_with_premerged_cache()` 合并 lower 索引，并可复用持久 premerged index cache；`stack_files()` 将 upper 与合并后的 lower 组合。不能把优化目标表述成“消除现有每次读都从顶到底线性遍历所有层”。剩余成本包括块 I/O、解压/远程访问、guest cache、索引构建与元数据规模。

`moffset` 也未必是宿主原始文件偏移：例如 layer 被 ZFile 包装时，它是解压后视图中的偏移。直接拿这个数字 mmap 压缩文件会读错数据。

## 1.5 snapshot / fork：最值得精读的调用链

用户 snapshot API 位于 [api/impls/sandbox.rs](../../../baselines/AgentENV/src/api/impls/sandbox.rs)，不是只读查询类的 `snapshots.rs`。它先 `Orchestrator::capture_snapshot()`，再 `SnapshotManager::publish_captured()`；运行态 capture 和 repository 发布是两个阶段。

当前 Firecracker capture 的关键顺序如下：

1. `SandboxBackend::snapshot()` 调用 `pause_to_dir()`；后者暂停 VM。只有存在可写 persistent volume 时，此处显式先调用 guest `sync`；普通 rootfs 路径没有无条件的 guest freeze/flush 协议。
2. `snapshot_to_dir()` 先保存内存：`create_state_only_snapshot()` 产生 `vm_state.bin`，`get_dirty_memory_ranges()` 获取范围，再由 `ProcessVmReader` / `process_vm_readv` 转成 OverlayBD memory layer。恢复来源已有的 memory lowers 会被继承。
3. rootfs 调用 `restack_snapshot_overlaybd_rootfs()`，经 `RestackSnapshot` RPC 到 daemon，再到 `ImageFile::create_snapshot_and_restack()`。
4. 在 image 独占锁内，旧 upper `close_seal_and_reopen()`，追加索引/trailer，rename 成不可变层；随后创建新 upper 并重新接在 lower 栈上，继续使用原 ublk 设备。
5. staging 生成 rootfs `image.json`、memory `mem_image.json` 和 manifest。超出层数预算时可能同步 compact；不能将所有 snapshot 都视为只有一次 rename。
6. `snapshot()` 原地恢复父 VM，返回带 artifact 生命周期 guard 的 capture handle；API 再负责持久发布。原生 `fork()` 也先捕获、恢复父 VM，再并发启动 children。

源码入口：[sandbox.rs](../../../baselines/AgentENV/src/sandbox/firecracker/sandbox.rs)、[overlaybd_snapshot.rs](../../../baselines/AgentENV/src/sandbox/firecracker/overlaybd_snapshot.rs)、[daemon server.rs](../../../baselines/AgentENV/storage/ublk-daemon/src/server.rs)、[LSMT readwrite.rs](../../../baselines/AgentENV/storage/overlaybd/src/lsmt/file/readwrite.rs)。

这里已有重要的失败语义：封层后部分失败属于 `Terminal`，上层应清理失去安全恢复条件的实例；封层前可恢复失败才返回 Running。新增 DAX 发布失败不能统一处理成“忽略错误，继续执行”。

另外，backend 的 pause 是捕获并暂停；orchestrator 的用户级 `pause_sandbox()` 还负责持久化 paused state、停止运行实例并释放资源。需要同时覆盖这两条语义，不能只测试 `fc_instance.pause()/resume()`。

## 1.6 restore、共享和持久化

`start_resume()` 为用户 rootfs 建立新的 runtime upper；内存则调用 [UblkDeviceManager::get_or_create_shared_mem()](../../../baselines/AgentENV/src/sandbox/ublk/device.rs)，以规范化后的 memory image config 路径为 key 复用设备，再用 [load_snapshot_file()](../../../baselines/AgentENV/src/sandbox/firecracker/instance.rs) 载入 VM。它不是依据任意文件内容做全局去重。

这一机制解释了现有实验：同一 memory snapshot 中已有的 guest page cache 可被恢复实例通过 COW 映射共享；fork 后新读入的冷文件通常在每个 guest 中建立私有 cache。原父 VM 是原地继续运行，其当前 RAM 也不能直接等同于 children 使用的 memory backing。

持久化模型分为三层：

| 对象 | 位置 | 保存什么 |
| --- | --- | --- |
| `FirecrackerSnapshotManifest` | [manifest.rs](../../../baselines/AgentENV/src/sandbox/firecracker/manifest.rs) | VM state、memory/rootfs 大小、drive 描述；运行时路径由 resolver 补齐，多个 path 字段 `serde(skip)` |
| `CommittedSnapshot` | [types/snapshot.rs](../../../baselines/AgentENV/src/snapshot/types/snapshot.rs) | rootfs / memory / attached-drive layer 引用、运行版本、上下文 |
| `RunnableSnapshot` / `SnapshotRuntimeResolver` | [repository/interfaces.rs](../../../baselines/AgentENV/src/snapshot/repository/interfaces.rs)、[runtime_support.rs](../../../baselines/AgentENV/src/snapshot/runtime_support.rs) | 将逻辑引用变成本节点可运行文件，并持有 artifact lease |

这里的 artifact 是快照需要的文件或数据对象，lease 表示“仍有人使用，暂时不能删除”。新增 DAX 数据需要遵循这个划分：repository 保存层编号与文件系统视图，resolver 找到本机共享数据文件，runtime 持有引用；不能只在 `FirecrackerCommonConfig` 加一个临时绝对路径。

## 1.7 可复用测试资产

- [tests/integration/fc.rs](../../../baselines/AgentENV/tests/integration/fc.rs)：磁盘状态 C/R、多次恢复独立写、父 snapshot handle 释放后的层链存活。
- [tests/integration/snapshot.rs](../../../baselines/AgentENV/tests/integration/snapshot.rs)：构建/派生快照、持久 snapshot 生命周期、随机生命周期与 artifact ownership。
- [src/orchestrator/tests.rs](../../../baselines/AgentENV/src/orchestrator/tests.rs)：mock 后端下的 snapshot/fork 状态机、recoverable/terminal 失败、部分 child 失败。
- [storage/overlaybd/src/image/image_file.rs](../../../baselines/AgentENV/storage/overlaybd/src/image/image_file.rs) 中的测试：封层不复制整份 upper、restack 后继续写、旧快照不变、rename 失败为 terminal；包含 hybrid upper。
- [storage/ublk-daemon/tests/ublk_daemon_test.rs](../../../baselines/AgentENV/storage/ublk-daemon/tests/ublk_daemon_test.rs)：daemon 与真实设备；[snapshot_benchmark.rs](../../../baselines/AgentENV/crates/benchmarks/benches/snapshot_benchmark.rs)：snapshot benchmark 入口。

这些测试覆盖了可复用骨架，但没有证明 DAX、guest 映射切换或 pmem C/R；新增部分的验收见 [实施计划](../design/03-implementation-plan.md)。
