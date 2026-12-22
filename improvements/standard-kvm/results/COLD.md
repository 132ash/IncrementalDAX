# 冷映射的独立小样

2026-12-22 · [三轮结果](RESULTS.md) · [原判据](../OPTIMIZATION.md#冷数据和回收后重访) · [构建](../../../evaluation/setup/README.md#标准-kvm-候选)

定版 O 降低了热文件映射首访的 EPT 缺页，但三轮冷映射均慢于 K。正式定版结束后，从 O 派生一个独立 VMM 构建 `47e3afb469a2f32b835e4de8ee02443186c22c0f6ee4873a1000c11d0d047e59`。只改变新映射请求 op6。沿用同一 guest、服务、页序、父代恢复顺序、CPU、预算、只读槽和 seccomp 策略，未提前访问测试文件。

- file 在实际映射 fault 发出请求后，对已验证的只读映射使用 MADV_WILLNEED，每次限当前有效来源且不超过 512 页，取消该请求的同步标准预填。
- near 保留相同文件建议，再对请求开头至多 16 页调用 KVM_PRE_FAULT_MEMORY。其他普通读、旧提示和恢复预填不变。

## 先过诊断，再测一次读窗

两组各自重新制备，先过 gate、错代拒绝、首读与回收重读、保持映射和边界检查，再各做一次独立、无追踪的 time-mmap。诊断的首次左路为 1 页驻留，重读前为 0，右路均为 1,024。首读与重读均恢复 1,024 页同帧，目标块读 0 B。各组含准备均有 18 个正常 VMM，外部私有调用与漏记为 0。

| 独立诊断 | 来源段 | 左首读文件建议 | 建议覆盖页 | 预填完成页 | 右首读 EPT 页 | 左首读 / 重读 ms | 组 CPU s | 峰值 MiB |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| O 的 long1 | 180 | 0 | 0 | 635 | 389 | 32.278 / 31.389 | 13.843 | 785.938 |
| file | 42 | 31 | 891 | 0 | 1,024 | 19.308 / 14.841 | 13.738 | 790.836 |
| near | 6 | 14 | 996 | 223 | 801 | 17.841 / 7.537 | 13.641 | 779.406 |

见[逐窗](cold/windows.csv)和[含各读序的诊断成本](cold/costs.csv)。左首读文件建议累计为 0.947、0.977 ms，near 同步预填另有 1.241 ms。两组建议中的重复页、超出本次完整扫描的页均为 0。右路开始时整文件已驻留，同样覆盖 891、996 页，文件建议没有新增驻留空间。未逐次观测不触发缺页的时序，无法判断有多少预读来晚或实际无用。

左路首次映射窗内，VMM 进程的 `read_bytes` 增量相对 4 MiB 有效数据，O、file、near 分别为 4.174、4.995、3.652 倍，重读为 20.970、25.028、19.818 倍。含命令启动、诊断与其他文件，不能直接归为目标文件的物理放大。来源段数也不同。固定扫描顺序只能确定建议的目标覆盖。

| 无追踪读窗 | 左路冷读 ms | 右路热读 ms | 右路含打开关闭 ms | 计时单元 CPU s | 峰值 MiB |
| --- | ---: | ---: | ---: | ---: | ---: |
| K 三轮中位数 | 6.842 | 3.688 | 3.984 | 4.342 | 741.62 |
| O 三轮中位数 | 24.241 | 1.791 | 1.909 | 4.254 | 744.06 |
| file 单次 | 14.653 | 11.260 | 11.598 | 4.386 | 742.70 |
| near 单次 | 14.347 | 2.688 | 2.822 | 4.390 | 746.33 |

[两次计时](cold/timings.csv)的来源分别为 183、182 段。读前左路 0 页、右路 1,024 页。冷读点值低于 O，仍高于 K，热读均慢于 O 中位数。没有把单次观察混入主表。K、O 的 CPU 和峰值分别从三个 mmap 单元 `files/mmap/result.json` 的 `host_total_cpu.usage_usec` 和 `memory_peak_bytes` 取中位数，包含该单元全部分支。该机制无法直接处理顺序小读、打乱读与 Ruff 恢复的差距。保留显式小样，未进入图回放。只有重复出现冷映射主导的实际任务，才需要再按来源和已驻留比例验证缩小同步范围能否减少净成本。

## 运行与复算

私有批次为 `/data/idax-standard-cold-Ujsdm8CF`。沿用[原机的 K、D 目录](AFTER.md#离线复算)，仅同启动时可以复用 D 的能力回执。构建完成后执行下列命令。四个单元均需依次通过，筛选失败时停止。

~~~bash
set -euo pipefail
K=/data/idax-standard-kvm-IHCqR5Uo
D=/data/idax-standard-after-FmJcydC0
C=$(sudo -n mktemp -d /data/idax-standard-cold-XXXXXXXX)
sudo -n mkdir "$C"/{meta,lock}
sudo -n cp "$D/host.json" "$C/"
sudo -n cp "$D"/lock/{fixture,file_rq.ko} "$C/lock/"
for mode in file near; do
    sudo -n /usr/bin/python3 -Bu -m improvements.standard-kvm.scripts.after "$C" "$K" screen "$mode" "$mode"
    sudo -n /usr/bin/python3 -Bu -m improvements.standard-kvm.scripts.cold sample "$C" "$K" "$mode"
done
~~~

本批 `meta/receipts.sha256` 的 SHA-256 为 `1e6afe9fb930ef11a416c1d324c0cfc63dd9f93fb2bcab5ca11e0ee7b6825a57`。离线出口把两次计时标为 cold 并补列来源段，保留执行时脚本。

~~~bash
set -euo pipefail
D=/data/idax-standard-after-FmJcydC0
C=/data/idax-standard-cold-Ujsdm8CF
sudo -n bash -ec 'cd "$1" && sha256sum --quiet -c meta/receipts.sha256' _ "$C"
out=$(sudo -n mktemp -d /data/idax-recalc-XXXXXXXX)
sudo -n /usr/bin/python3 -B -m improvements.standard-kvm.scripts.cold export "$D" "$C" "$out/cold"
sudo -n diff -rq improvements/standard-kvm/results/cold "$out/cold"
sudo -n rm -r "$out/cold"
sudo -n rmdir "$out"
~~~
