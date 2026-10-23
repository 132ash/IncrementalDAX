# A9 环境检查，非 A9 验收

2026-10-21：QEMU 8.2.2 + KVM + 本机 6.19.9+ 内核/模块 + virtio-pmem。

运行：

```bash
python3 incremental-dax/linux/env/probe.py \
  --log /tmp/incremental-dax-env-kvm.log
```

实际结果见 [2026-10-21-kvm.log](2026-10-21-kvm.log)。设备 dax=1；stock ext4
只读挂载后 STATX_ATTR_DAX 有效，两页 read/mmap 字节正确，关闭 fd 后 mmap 继续可读；
ftrace 显示 1 次 dax_iomap_rw 和 2 次 dax_iomap_fault。

本次不连接 A1–A8，不验证层映射、多挂载、共享驻留、COW 或 checkpoint。
因此 A9 状态仍为未完成。没有修改宿主内核、加载宿主模块或格式化任何宿主块设备。
脚本只生成/格式化新临时文件，VM 退出后清理临时产物，保留指定的日志。

详细环境缺项和实现设计见 [准备指导](../../../../docs/agentenv-incremental-dax/archive/04-environment-and-dax-design.md)。
