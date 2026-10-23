# Guest 内核与测试环境

在项目根目录执行 `source env.sh`，进入 `/home/shao/IncrementalDAX_moti/incremental-dax`。
所有内核都是 guest 内核；不安装到宿主 `/boot`，不修改 GRUB。

```text
linux/
  env/                  受版本管理的构建、启动、测试脚本
  vendor/linux/         Linux 6.19.9 独立源码树，分支 incremental-dax（忽略）
  vendor/xfstests/      上游文件系统测试源码（忽略）
build/
  kernel-basic/         普通 guest 内核、配置、构建产物
  kernel-kasan/         KASAN + lockdep + 故障注入内核
  kernel-kcsan/         常规 KCSAN + 故障注入内核
  kernel-kcsan-strict/  严格 KCSAN 诊断内核
  guest-root/           guest 根文件系统构建目录，包含 root 所有的文件
  probes/               冒烟测试的临时 initramfs/数据文件
runtime/
  images/guest-root.ext4    共享的工具根盘，作为只读基础镜像
  runs/<时间-配置>/        每次运行独立的根盘 overlay、test/scratch/pmem
results/environment/    配置、构建日志、串口日志与验证摘要
```

`vendor/`、`build/`、`runtime/`、工具链不进入主仓库。源码树自己保留 Git 元数据；
今后内核功能修改应通过项目内补丁或明确的源码提交保存，不能只依赖被忽略目录。
A9 的 guest 驱动、ext4/DAX 补丁和定制 QEMU 已保存在 `idax/`、`patches/`、`qemu/`。
功能构建及验证见 [A9 操作说明](../steps/A9/README.md) 和
[A10 私有写入](../steps/A10/README.md)、[A11 混合 mmap](../steps/A11/README.md)、
[A12 checkpoint](../steps/A12/README.md) 和 [A13 后台准备](../steps/A13/README.md)。
upper、checkpoint、ready 模块和 0004–0006 补丁均在这些受版本管理的目录中。
下文仍描述原有环境测试入口。

## 构建与验证

```bash
source env.sh
bash linux/env/build-kernel.sh basic
bash linux/env/build-kernel.sh kasan
bash linux/env/build-kernel.sh kcsan
bash linux/env/build-rootfs.sh
python3 linux/env/probe.py --log results/environment/probe-basic.log
python3 linux/env/run-guest.py --profile basic
python3 linux/env/run-guest.py --profile kasan
python3 linux/env/run-guest.py --profile kcsan
# 已按 A9 文档构建后，运行分层 DAX 功能验收
python3 linux/env/run-guest.py --suite a9 --profile basic
# 已按 A10 文档构建后，验证按页写入与文件操作
python3 linux/env/run-guest.py --suite a10 --profile basic
python3 linux/env/run-guest.py --suite a11 --profile basic
python3 linux/env/run-guest.py --suite a12 --profile basic
python3 linux/env/run-guest.py --suite a13 --profile basic
# A13 的自然回收验收通过 steps/A13/test.sh basic 运行
```

额外的严格 KCSAN 模式使用 `build-kernel.sh kcsan-strict` 和
`run-guest.py --profile kcsan-strict`。首次严格运行在原生内核报告 VFS/lockref
竞争，已按失败保留；详情见 [验证结果](../results/environment/README.md)。
常规模式沿用内核 KCSAN 默认检测规则；它的通过不能证明严格模式诊断已解决。

内核构建默认并发 8，可设置 `DAX_BUILD_JOBS`。内核配置首次生成后保留，开发者可以
在 `build/kernel-*/.config` 上用 menuconfig 调整；脚本不在增量编译时覆盖手工配置。
启动所需 virtio/ext4/DAX/9p 驱动内建，因此 guest 不依赖宿主模块。

根盘构建使用 sudo 和隔离 mount namespace 的 chroot；下载 Ubuntu 包、构建 xfstests，
不启动 chroot 服务。根盘只含实验工具，不含宿主用户目录或认证信息。
每次启动新建 qcow2 根盘 overlay 和一次性 test/scratch 盘，测试结果不污染基础镜像。
`runtime/runs/` 留存以便排错，会随运行增长；VM 退出且确认不再需要时可删除对应目录。
不要在 guest 运行期间重建其基础根盘。

## 交互使用

```bash
source env.sh
python3 linux/env/run-guest.py --profile basic --interactive
```

guest 通过串口进入 shell，项目文件只读挂在 `/host`；从 shell 退出会关闭 VM。
默认使用 QEMU 用户态 NAT，无宿主端口转发。guest root 为 `/dev/vda`，
测试盘 `/dev/vdb`，scratch `/dev/vdc`，共享 DAX 测试设备 `/dev/pmem0`。
测试脚本只格式化这次启动创建的 guest 测试盘。

自动验证覆盖原生 ext4 DAX read/fault、关闭 fd 后映射存活、fsx、fsstress、xfstests
generic/001 和本地 HTTP 输入；它验证工具与环境，不是新分层文件系统验收。

历史宿主内核探测方式仍可显式运行：

```bash
python3 linux/env/probe.py --kernel /boot/vmlinuz-6.19.9+ \
  --release 6.19.9+ --host-modules --log /tmp/dax-host-kernel-probe.log
```
