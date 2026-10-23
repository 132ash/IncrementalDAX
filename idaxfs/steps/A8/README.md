# A8：保存、重开与引用回收

目的：视图跨进程保留内容/身份，删除快照不能破坏实例、准备任务或映射。

`ViewRepository` 提供 save_view/load_view/delete_view/collect。load_view 返回 ViewHandle，
它对视图引用的所有层持有共享 flock。Instance 同样自动持有 ViewHandle；PageMapping
持有自己的 lease。进程意外退出会由内核释放锁，不会遗留虚假的活跃计数。

保存的 views/*.json 是持久根；封层实例在 instances.json 登记恢复根，published.json
和 seal.json 被 GC 扫描。只有关闭实例并显式 forget_instance 后，才放弃其恢复能力。
这样封层后进程退出、尚未来得及另存快照时也不会丢失数据。活跃实例不能被 forget；
存在中断的 seal 时需先恢复。未 checkpoint 的私有写仍不承诺崩溃恢复。

GC 独占 lifecycle.lock，打开/保存/准备/封层持共享锁直到取得 lease；A13 已将慢源读取
移到该全局锁之外，由来源/输出对象 lease 保护，GC 无需等待慢源。单层打开与删除
另由 catalog.lock 串行化。GC 只对无持久根且能取得排他 lease 的对象删链接和准备页。
保留编号墓碑：同来源重新导入/重新准备仍沿用原 LayerId。不会移动活跃数据。
封层成功后删除旧 upper 的多余硬链接，并以持久递增序号分配新 upper，避免复用来源名。
外部导入文件由调用方所有，GC 只回收 store 拥有的链接，不删除调用方原文件。

运行 `bash test.sh`。独立进程保存/加载；进程在登记后直接 exit（不运行 Drop）再恢复；
父快照删除而子存活；最后视图删除但 mmap 存活；最后使用者释放才回收；保存失败；
并发加载/回收；组合页回收再生成保留身份。故障注入不等同于硬件断电测试。

裸 ViewIndex 是纯索引，不持有生命周期引用；跨 GC 保存到内存时需用 repository.pin。
裸 FileRegion 同理；实际映射必须经 SharedPageStore 获得 PageHandle。
持久化大视图目前全量序列化索引，尚未优化共享节点的磁盘表示。
