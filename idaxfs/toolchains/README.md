# Rust 工具链

`rust/` 保存项目 Rust 1.94、rustup 和 Cargo 缓存，由 Git 忽略。执行 `source ../env.sh` 会选择该工具链并进入项目目录。重新安装时，将 `RUSTUP_HOME` 设为 `toolchains/rust/rustup`，`CARGO_HOME` 设为 `toolchains/rust/cargo`。
