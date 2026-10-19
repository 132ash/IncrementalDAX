# A1 实测结果

2026-10-19，Linux x86_64，Rust 1.94.0。执行 `cargo test --offline --test a1`。

结果：2 passed，0 failed，0 ignored。16 个线程返回同一 LayerId；移动源路径后通过
旧编号读回原字节且 inode 不变；不同层同偏移读取不同内容；可写输入和越界读取被拒绝。

当前机器系统 Rust 为 1.75，验证使用 `/tmp/incremental-dax-toolchain` 下的临时工具链。
复跑时可使用已有 Rust 1.94+，或设置：

```bash
export PATH=/tmp/incremental-dax-toolchain/rustup/toolchains/1.94.0-x86_64-unknown-linux-gnu/bin:$PATH
export CARGO_HOME=/tmp/incremental-dax-toolchain/cargo
bash incremental-dax/steps/A1/test.sh
```

边界：对遵守所有权移交协议的进程保证只读；不会撤销外部进程预先持有的写 fd。
内核写保护和 DAX 映射属于后续步骤，未在此验证。
