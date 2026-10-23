# 优化前版本的复现

本次对照使用修改前已构建的普通 guest 内核、QEMU 和宿主控制代码；存储适配器用 release 重新构建后保存，随后才修改索引加载实现。源码及二进制 SHA-256 在 [environment.json](results/environment.json) 中，作用是核对实验输入，不参与文件系统的数据去重或索引。

[baseline.patch](baseline.patch) 从本次完成后的版本恢复这些性能相关文件到优化前状态。它保留此前正确性审查的修复。应在**单独工作副本**中应用，避免覆盖当前开发工作区：

```bash
# 在含本次提交的独立工作副本根目录
# 工作副本的 vendor/toolchain/guest 环境按 linux/README.md 准备
# 不与正在使用同一 vendor 源码树的构建并行
git apply --unidiff-zero incremental-dax/performance/baseline.patch
source incremental-dax/env.sh
python3 linux/idax/prepare.py
bash linux/qemu/build.sh
bash linux/env/build-kernel.sh basic
cargo build --release --features overlaybd --bin idax-control
```

将此副本的以下产物复制到**优化后工作区**的 `incremental-dax/build/performance-baseline/`：

| 优化前产物 | 目标相对路径 |
| --- | --- |
| `build/kernel-basic/arch/x86/boot/bzImage` | `bzImage` |
| `build/qemu/qemu-system-x86_64` | `qemu-system-x86_64` |
| `target/release/idax-control` | `idax-control-release` |
| `linux/qemu/*.py` | `linux/qemu/` 中同名文件 |

然后在优化后工作区运行 `performance/run_matrix.py`。before/after 使用同一性能驱动、同一工作负载生成规则、相同虚拟 CPU/内存与存储位置；可执行文件和宿主映射/绑定实现按模式切换。

初次复现不要求二进制哈希与本机相同：编译器路径、内核构建编号等会改变产物。应记录实际工具链和新一轮结果，不能把此处的耗时当作跨机器常数。
