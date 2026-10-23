# 优化后的正确性验证

本轮结果见 [机器摘要](results/summary.json)。所有 guest 用真实 KVM；没有将模拟 QMP 的单元测试当作真实设备验收。

| 检查 | 结果 | 覆盖范围 |
| --- | --- | --- |
| Rust + OverlayBD | 37 项通过 | 原审查回归，新增 mmap 索引读取对截断、越界 ID、超大节点长度的拒绝 |
| Python 运行时表与绑定 | 4 项通过 | 100 轮随机覆盖与独立逐页 oracle 对比；重复代际、错误 delta 不修改原表；1 TiB 合成地址空间不展开基础页；物理区间合并、授权空洞、部分完成重试 |
| A9～A13 basic | 全部通过 | 共享、COW、文件操作、mmap、checkpoint、后台准备 |
| A9～A13 KASAN + lockdep | 全部通过 | 相同功能与真实文件系统压力，无 KASAN/lockdep 报告 |
| A9/A10/A12/A13 KCSAN | 通过 | 共享、私有写入、封层与准备交接 |
| A11 KCSAN | **失败，保留报告** | fsx/fsstress 与字节/e2fsck 断言完成，但出现原审查中相同地址的 `_find_next_bit` 竞争诊断 |
| 性能矩阵 | 60 次 checkpoint 全部通过 | 每轮 mmap/read 字节一致，最终 e2fsck、绑定引用归零；不同设备容量、修改量、逻辑分布 |
| 大增量 | 3 轮通过 | 每轮应用改 1,024 页，实际封层超过 1,024 页；仍仅每轮新增一条绑定，不再被“每页一个绑定”限制 |
| 连续历史 | 20 轮通过 | 随机分散写入、重叠覆盖、旧/新数据一致性及最终引用释放 |
| 中止后再次修改 | 3 轮通过 | PREPARE 后 ABORT，重新通过 mmap 修改已写回页，再 checkpoint；验证脏标记重建，无丢写 |
| OverlayBD 重放 | 60 轮通过 | log/hybrid 两种布局重放相同逻辑页，restack 后逐修改页比较字节 |

新增的实际设备负面验证：

- QMP 批量中第一条绑定成功、第二条范围无效：新绑定被回滚，原有绑定不动，退役代际保留；随后控制器可恢复。
- INSTALL 在前面的页已取得临时引用后，最后一页 offset 错误：拒绝后仍能重试正确 delta。
- INSTALL 打开新 upper 的 fd 无效：撤销预留和临时引用，原视图不改变。
- 已有故障恢复继续覆盖 after-seal / after-bind / after-publish、重复请求、原 fd/VMA 和匿名 MAP_PRIVATE 内容、打开后 unlink 文件、新 QEMU 重建布局。
- A13 的 READY 页在其他页 checkpoint 后仍可访问，迟到的旧代际完成不能覆盖新视图。

A11 的 KCSAN 读地址 `ffffffff839d7ec0` 在当前 `System.map` 中对应 `nohz+0`，与原审查相同。见 [符号记录](results/kcsan-symbol.txt) 和 [完整日志](results/A11/kcsan-main.log)。报告缺少 writer 调用栈，根因仍未收敛；本轮未忽略报告、关闭检测或修改调度器代码。这一项不计为通过，不能据其余测试宣称“无 bug”。

大增量与长历史验证和 sanitizer 套件同时运行，只用于正确性；其中的耗时不纳入隔离运行的性能矩阵。

## 原始结果与复现

- [Rust 日志](results/core.log)、[测试清单](results/test-list.log)、[Python 日志](results/python-tests.log)。
- [A9](results/A9)、[A10](results/A10)、[A11](results/A11)、[A12](results/A12)、[A13](results/A13) 分别保留 basic / kasan / kcsan 摘要与 guest 日志。
- [大增量](results/large-delta)、[20 轮历史](results/long-chain)、[中止后重写](results/abort-redirty)。

```bash
source env.sh
cargo test --features overlaybd
python3 -m unittest discover -s performance -p 'test_*.py' -v
# 重建后运行完整 A9～A13；按运行生成新结果目录，保留失败。
bash tests/audit.sh basic kasan kcsan

python3 performance/checkpoint_bench.py --mode after --pages 1024 --rounds 3 --output results/my-large
python3 performance/checkpoint_bench.py --mode after --pages 64 --pattern scattered --rounds 20 --output results/my-chain
python3 performance/checkpoint_bench.py --mode after --pages 64 --rounds 3 --abort-once --output results/my-abort
```

Rust 格式、Python 编译、shell 语法、相对文档链接和 源码/文档的 Git 差异空白检查也已通过；机器日志保留原始空白格式。测试范围仍是实验性独立文件系统，不涵盖真实掉电和任意进程的完整 VM 保存/恢复。
