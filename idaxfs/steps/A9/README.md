# A9：独立层文件的只读 DAX 视图

本步落实 [DAX 计划 5.1.3–5.1.4](../../../docs/agentenv-incremental-dax/design/05-dax-implementation-plan.md)：
将 A1–A8 的逻辑块视图连接到真正的 guest ext4 read/mmap，并在 VM 启动后追加独立文件绑定。
验收结果和原始记录入口见 [RESULTS.md](RESULTS.md)。

## 先理解本步做什么

测试的文件系统是一个 32 MiB、4 KiB 块大小的真实 ext4。目录、权限、硬链接、符号链接、
稀疏文件和 inode/extent 仍由 ext4 解释。数据来自基础镜像、A5/A6 原位封层、LZ4 zfile、
组合页、尾页和显式零页。每个挂载有独立块设备、superblock 和 inode；共享的是后端页。

VM 启动时只有一个自定义 PCI 设备，预留 256 MiB DAX 地址。宿主向其中的空闲地址绑定
独立只读文件片段。随后新增的层也绑定到这个设备，设备数量、已有绑定及原来的 fd/VMA 不变。
新逻辑视图在新的独立块设备上挂载，旧 fd/VMA 继续读旧视图；**同一挂载切换到新视图属于 A12**。

```text
应用文件 offset
   ↓ ext4 inode/extent
逻辑设备字节 offset
   ↓ guest 中不可变的 extent 数组（BIO 与 DAX 共用）
PCI DAX 地址 offset
   ↓ QEMU 的稳定只读绑定
宿主独立文件 inode + 实际 file_offset
```

文件偏移、逻辑块偏移、层内偏移和 PCI 地址是不同坐标。宿主的用户态 mmap 指针不会直接传给 guest。

## 代码边界

| 位置 | 职责 | 不承担的职责 |
| --- | --- | --- |
| [`src/export.rs`](../../src/export.rs) | 调用 A3/A4，生成完整页清单；合并同对象、同来源的连续范围；持有 lease | 不分配 GPA，不解释 ext4 |
| [`linux/qemu/bindings.py`](../../linux/qemu/bindings.py) | 验证授权清单、分配空闲地址/记录、去重、传递只读 fd 和 lease、回滚未发布绑定 | 不处理文件 fault |
| [`linux/qemu/qmp.py`](../../linux/qemu/qmp.py) | QMP 请求及 SCM_RIGHTS 文件描述符传递 | 不决定哪些文件可导出 |
| [`linux/qemu/idax.c`](../../linux/qemu/idax.c) | 固定 PCI 设备、只读 KVM backing、动态 bind/query/unbind、guest 引用计数 | 不读写层索引，不复制层正文 |
| [`linux/idax/idax.c`](../../linux/idax/idax.c) | 注册 `dev_pagemap`，创建只读 block/DAX 逻辑设备，统一 BIO 与 direct_access 查询 | 不解析宿主路径或压缩格式 |
| [`linux/patches/0001-idax-shared-read-only.patch`](../../linux/patches/0001-idax-shared-read-only.patch) | ext4 共享 iomap；DAX folio 归属同步和最终清理 | 不实现可写 COW |
| [`linux/patches/0003-mm-folio-nid-read-once.patch`](../../linux/patches/0003-mm-folio-nid-read-once.patch) | NUMA 节点查询对并发变化的 folio flags 使用 READ_ONCE | 不修复早期 VFS/lockref 严格 KCSAN 诊断 |
| [`src/bin/a9-fixture.rs`](../../src/bin/a9-fixture.rs) | 测试用真实层/视图构建器，复用 `Instance::write/seal` 和 OverlayBD zfile | 不是设备运行时依赖 |

Linux 基线是 6.19.9，QEMU 基线是 8.2.2。受版本管理的代码在上表目录中；
`linux/vendor/` 的大源码树仍被忽略。`linux/idax/prepare.py` 检查补丁是否已应用，
然后将这些源文件复制到 vendor 树。修改时应编辑上表中的文件，而非仅编辑 vendor 副本。

## 一次读取和一次追加如何完成

1. **生成授权清单。** `ViewExport::prepare` 遍历 A2 视图，对每页调用 A4。
   raw 完整页保留原 inode/offset；压缩、组合、尾页和零区间由 A3 准备为共享完整页。
   只合并来源身份和实际文件偏移均连续的范围，跨来源边界一定分开。
   清单包含 generation、LayerId、层偏移、实际文件偏移、长度及宿主 device/inode。
2. **维持回收引用。** Rust 导出对象持有 PageHandle；交接前保存 `prepared_view()`，
   将生成的组合页也纳入持久 root。Python 在 lifecycle 共享锁内取得层 lease 和只读 fd，
   经 QMP 交给 QEMU。QEMU 保留 lease，控制进程关闭自己的 fd 不会提前解除它。
3. **绑定设备地址。** QEMU 将整段地址预先映射为只读匿名零页，再以 `MAP_SHARED|MAP_FIXED`
   替换未使用范围的 backing。文件正文没有搬入另一个池文件；既有有效绑定从不挪动。
   必须有 `KVM_CAP_READONLY_MEM`，整个数据 BAR 设置为只读；没有该能力则启动失败。
   对齐、EOF、可写 fd、地址重叠、过期 generation 和记录上限均会检查。
4. **创建逻辑视图。** guest 的 `IDAX_CREATE` ioctl 接收已绑定的 extent 数组，校验完整覆盖、
   4 KiB 对齐、binding generation 和授权边界，先取得设备引用再发布 `/dev/idaxN`。
   ext4 元数据 BIO 与 DAX 数据查询查同一个不可变数组，查询不到的地址返回错误。
5. **建立共享 PTE。** ext4 只对声明共享能力的只读 DAX 设备设置 `IOMAP_F_SHARED`。
   不同 inode 的 xarray 锁不足以保护同一物理 folio，因此补丁用一个短时自旋锁保护归属更新。
   最后一次解除关联时清零与 index 复用的 share 字段。A9 只返回一个连续 4 KiB 页，
   避免不同别名对同一 folio 建立不同 compound order；不支持 PMD 大页优化。
6. **启动后追加。** 测试在旧 mmap 存活时调用 A5/A6 生成第二个封层。VMM 只新增一个
   4 KiB 文件绑定，发布新逻辑视图；第三个挂载读取新页，旧挂载继续读原内容。
   原层 inode/正文偏移和 KVM slot 不改变。
7. **解除引用和回收。** 有打开的 block 设备、挂载或保留文件的 VMA 时，`IDAX_DESTROY`
   返回 EBUSY。关闭、卸载后才删除 disk、撤销 DAX host、等待 direct_access 读者退出、
   释放 binding 引用。QEMU 只在引用为零时恢复零占位并关闭 fd/lease。
   另一 VM 的独立 lease 继续保护同一宿主对象；最后一个引用退出后 A8 GC 才能回收。

`x-idax-bind` 的同 generation、同对象、同范围重试不会重复映射；同 generation 的成功 unbind
可以重试。释放后的记录复用必须增加 generation；控制器重连时同时查询已退役记录的代际，
避免重连后把旧编号误当作首次使用。QMP 是受信任的宿主控制面，guest 不向它提交路径。
授权范围来自 Rust 已验证的清单；Python 不允许扩大其中的范围。guest 驱动负责如实执行引用协议。

## 如何运行

在现有工作区，内核源码、Rust 和 guest 根盘已经具备。新增的 QEMU 构建依赖是
`ninja-build libglib2.0-dev libattr1-dev`；本次也安装了 `libpixman-1-dev libcap-ng-dev`。
如果在新机器重建，先按 [环境说明](../../linux/README.md) 准备基础环境，再取得 QEMU：

```bash
source incremental-dax/env.sh       # 在仓库根目录执行；之后位于 incremental-dax
# 仅在 linux/vendor/qemu 不存在时执行
git clone --depth 1 --branch v8.2.2 https://github.com/qemu/qemu.git linux/vendor/qemu

# 完整 A9 验收：构建、A1–A9 回归、三类内核各两台 VM
bash steps/A9/test.sh
```

脚本不会安装宿主内核或修改启动项。唯一需要运行时 sudo 的测试是 basic 配置的受限 cgroup
内存压力：`memory.max=2 GiB`、禁止 swap，只放入这次测试的两个 QEMU 和 96 MiB 压力进程；
测试退出后删除该 cgroup。不会对共享宿主执行全局 `drop_caches`。

构建已有时，可以只跑对应部分：

```bash
source env.sh
cargo test --test a9
cargo build --features overlaybd --bin a9-fixture
python3 steps/A9/run.py --profile basic --pressure
python3 steps/A9/run.py --profile kasan
python3 steps/A9/run.py --profile kcsan
# 统一 guest 启动入口也支持 A9（不附带压力测试）
python3 linux/env/run-guest.py --suite a9 --profile basic
```

`--validation-dir <目录>` 可将成功结果保存到独立目录，避免覆盖原验收数据；失败现场始终保留在 `runtime/runs/`。

`--single-vm` 仅用于排错，不能替代完整双 VM 验收。`run.py` 使用小型 initramfs 进入现有工具根盘，
每次建立独立 qcow2 root overlay；不需要为了测试脚本修改重新制作基础根盘。
每次现场保留在 `runtime/runs/a9-*`，通过的日志和统计复制到 `steps/A9/validation/`。
脚本以断言、退出码、明确 PASS 标记及内核诊断检查决定成功，不把 VM 正常关机当作通过。

## 测试分别证明什么

| 测试 | 目的及检查方式 |
| --- | --- |
| `test.rs` | 原 inode/offset、覆盖范围不泄露旧来源、组合/零/尾/编码适配页只准备一次、导出 lease 与 GC、错误清单 |
| `a9-fixture` + `guest_test.py` | 同一个 ext4 同时包含 raw、A6 封层、真实 LZ4 zfile、跨来源组合页和零填充尾页；直接比较字节 |
| 独立挂载 | 检查不同 `st_dev`、目录权限/链接/稀疏文件；比较两套用户 PTE 的 PFN 及设备页的共享计数 |
| DAX 路径 | ftrace 必须命中 `dax_iomap_rw`、`dax_iomap_fault`；inspect 扫描文件 xarray，数据 folio 数必须为零 |
| 只读保护 | 文件写、block 写、可写 MAP_SHARED 被拒绝；guest root 通过 `/dev/mem` 尝试写数据和未绑定地址，内容保持不变 |
| 引用生命周期 | 一方卸载后另一方继续读；关闭 fd 后 mmap 仍存活；四进程共 400 轮 mmap；完整挂载/卸载再重复 8 轮 |
| 动态绑定 | 旧 mmap 存活时增加一个新文件；新视图经 DAX 读到新页；旧页、旧绑定、KVM slot 保持不变 |
| `host_checks.py` | 对真实 QEMU 测试重复请求、对齐/范围/EOF/可写 fd/重叠/代际错误；另检查容量/记录耗尽和部分 bind 失败回滚 |
| 跨 VM 与 GC | 两个 QEMU 映射相同 device/inode/offset；smaps 存在实际 Shared_Clean；一方 unbind/退出后另一方继续读；lease 防止提前 GC |
| `pressure.py` | memory.high 触发局部自然回收，检查 pgscan/pgsteal、映射 RSS 下降、无 OOM；随后旧 PTE 从原对象重新读取正确数据 |
| KASAN/KCSAN | 同样的双 VM 功能/并发/卸载测试；任何 WARNING、BUG、KASAN、KCSAN、Oops 或锁诊断均失败 |

设备层对非法裸写的行为是 **KVM 退出后丢弃写入，后端字节不变**，并不向 `/dev/mem` 调用者保证
一个同步 EROFS。文件和块设备写入才返回权限/只读错误。MAP_PRIVATE 的修改生成进程私有匿名页，
测试确认它不污染文件或其他实例。

## 边界与下一步

- 固定 256 MiB 地址、1024 条 binding、16 个逻辑视图，每视图最多 65536 个 extent；
  耗尽明确失败。记录/地址只在 guest 排空并且 VMM 确认解绑后复用，不自动压实。
- guest 页描述覆盖整个 aperture，本次为 4 MiB；它不是文件正文副本。QEMU 层页可被自然回收，
  不使用 mlock；DAX 索引条目和 ext4 元数据缓存不算重复文件数据缓存。
- 本步只接受干净的只读 ext4。fixture 在分层前通过 `e2fsck -fn`；只覆盖既有文件的数据块和
  已确认空闲的零块，因此没有待回放 journal。脏 journal 的可写恢复不能由 noload 代替。
- 读写混合 folio/COW、在线替换已挂载视图、保持原 fd/VMA 看到新版本、持久增量索引和完整
  prepare/commit/finish 崩溃恢复分别属于 A10–A13。A9 控制器可查询现存绑定，不是完整恢复协调器。
- 实验设备只在 VM 进程退出时整体销毁，禁止 hot-unplug 和 QEMU migration；没有实现硬件
  poison 反向定位/恢复。普通文件 backing 的只读共享测试不依赖这些能力。
- DAX 归属锁当前为全局短锁；本步验证正确性，没有宣称大规模 fault 吞吐已经优化。

相关接口依据：[KVM 内存区间接口](https://docs.kernel.org/virt/kvm/api.html)、
[Linux DAX 接口说明](https://docs.kernel.org/filesystems/dax.html)。具体行为以本项目补丁、
绑定记录及实际 guest 验证为准。
