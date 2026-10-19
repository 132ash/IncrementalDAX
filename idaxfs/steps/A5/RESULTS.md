# A5 实测结果

2026-10-19，`cargo test --offline --test a5 -- --nocapture`：2 passed，0 failed，0 ignored。

首次局部修改：私有文件 4096B、私有页 1、COW 4096B。重复改同页以及完整覆盖另一页
不增加 COW 字节。未修改页身份不变，另一实例的全部 12288B 原始数据不变。
跨页零写、flush 和边界拒绝通过；500 轮随机写/清零与独立字节数组逐轮一致。
