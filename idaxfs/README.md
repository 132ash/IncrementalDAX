# Incremental DAX

IDAX 面向从同一镜像或 checkpoint 派生的 Agent 沙箱。它让不可变文件正文在宿主物理内存中共享，修改继续使用各 VM 的普通文件缓存和私有 upper；新修改封存后，也可被父子沙箱共享。

当前实现使用 ext4、OverlayBD native 后端、共享只读块索引、紧凑映射窗口与短期 read 路径，并协调增量 checkpoint 和完整 VM 恢复。

[源码与机制](../docs/README.md) · [内核接口](../docs/interfaces.md) · [依赖](dependencies/README.md) · [工具链](toolchains/README.md)

## 独立构建

以下命令从仓库根开始，在独立的开发环境中使用。主实验使用[两套指定安装](../evaluation/setup/README.md)。

```bash
# 0. 从上游源码准备独立存储依赖
/usr/bin/python3 idaxfs/dependencies/prepare_agentenv.py

# 1. 进入 idaxfs 并加载环境与固定 Rust 版本
cd idaxfs
source env.sh
rustup toolchain install 1.94.0 --profile minimal && rustup default 1.94.0

# 2. 准备 Linux 6.19.9 与 QEMU 8.2.2 源码并自动应用 5 个核心补丁
#    (linux-build, linux-filesystem, linux-memory, kvm-source-mapping, qemu-idax)
/usr/bin/python3 linux/idax/prepare.py

# 3. 编译 QEMU (含 incremental-dax PCI 设备)
bash linux/qemu/build.sh

# 4. 编译 Guest 内核与 L1 Host KVM 扩展内核
DAX_BUILD_JOBS=16 bash linux/env/build-kernel.sh basic
DAX_BUILD_JOBS=16 bash linux/host-kvm/build-lab.sh

# 5. 构建 Guest 根文件系统
bash linux/env/build-rootfs.sh

# 6. 编译 IDAX Rust 存储服务 (开启 ublk)
cargo build --release --features ublk --bins

# 7. 编译对比基线 AgentENV 持久化 ublk 守护进程
cargo build --release --locked \
  --manifest-path vendor/agentenv/Cargo.toml \
  -p uvm-ublk-daemon \
  --target-dir build/agentenv-durable-target \
  -j 8
```

## 验证

在仓库根执行公开目录检查和无需 VM 的回归。

~~~bash
/usr/bin/python3 -B idaxfs/scripts/check_layout.py
/usr/bin/python3 -EB -m pytest -q -p no:cacheprovider idaxfs/tests/unit
~~~

在 `idaxfs/` 加载 `source env.sh` 后，用 `cargo test --features ublk --bin idax-overlaybd` 检查存储实现。虚机验证见[测试入口](tests/run.py)。[底层支持](benchmarks/README.md)提供夹具与观测工具。
