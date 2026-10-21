# 项目工具链

`rust/` 保存项目独立的 cargo 缓存、rustup 和 Rust 1.94 工具链，不进入主仓库。
执行 `source ../env.sh` 会使用这里的工具链并进入项目工作目录。
系统 `/usr/bin/rustc` 和宿主引导配置不受影响。

此目录中的内容从先前已验证的 `/tmp/incremental-dax-toolchain` 完整复制，
不再依赖临时目录存活。重新安装时将 RUSTUP_HOME/CARGO_HOME 设置到同样位置。
