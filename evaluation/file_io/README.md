# 普通文件与标准 pmem 诊断

[统一命令](../README.md) · [构建](../setup/README.md) · [本批验收](../../improvements/shale-comparison/results/ACCEPTANCE.md) · [回执复算](../../improvements/shale-comparison/results/MEASUREMENTS.md)

这里使用合成文件和实际虚拟机。`file-io` 复用 AgentENV 的启动、同机保存、父退出、派生和回收路径。`file-pmem` 独立启动带标准 virtio-pmem 的 QEMU。它可以配置 guest OverlayFS，没有快照或 Seal。带逐页探针的诊断仅用于机制核对。独立计时入口使用无探针的两路新后继。

## 从实验机运行

需要匹配 `opt19-next/integrated` 的 guest 内核构建目录和 `Module.symvers`、GCC、静态 libcrypto、Python 3.12 与现有运行环境。标准 pmem 还需要实验机的 `/boot/vmlinuz-$(uname -r)`、同版本未压缩的 `nd_btt`、`nd_pmem`、`nd_virtio`、`virtio_pmem`、内建 ext4 DAX、OverlayFS、virtio-blk、tracefs、kprobe、KVM、静态 BusyBox、QEMU、cpio 与 e2fsprogs。容量镜像还依赖锁定的 OverlayBD 工具、系统 Python 标准库和回环端口。

选择全新的私有批次，外层目录必须允许工程组穿过。下例给出本机 CPU 集和批次内标签。每个阶段运行一次，完成前一项后再启动下一项。若出现校验或回收失败，保留回执，停止该路径后续试验。复核已保存数据请直接用[复算命令](../../improvements/shale-comparison/results/MEASUREMENTS.md)。

~~~bash
set -euo pipefail
run="$PWD/evaluation/run.sh"
"$run" test
private=$(mktemp -d /data/idax-shale-comparison-XXXXXXXX)
chmod 0750 "$private"
batch="$private/base"
"$run" init "$batch"
"$run" file-build "$batch"
"$run" prepare "$batch" C django
run_file_diagnostic() {
    sudo -n numactl --physcpubind=16,18,20,22,24,26,28,30 --membind=0 \
        "$run" file-io "$batch" "$@"
}
run_file_diagnostic gate C gate1
run_file_diagnostic main C main1
"$run" prepare "$batch" MS django
run_file_diagnostic requests C req2
run_file_diagnostic holes C holes1
run_file_diagnostic small C smallC
run_file_diagnostic ranges C ranges1
run_file_diagnostic small M smallM
run_file_diagnostic small S smallS
sudo -n numactl --physcpubind=32,34,36,38,40,42,44,46 --membind=0 \
    "$run" file-pmem "$batch" pm2 partial-64 page-64 open-64 \
    partial-4 page-4 open-4 partial-512 page-512 open-512 cap2 cap8 cap32
run_file_diagnostic cap2 C c2a
run_file_diagnostic cap8 C c8a
run_file_diagnostic cap32 C c32a
run_file_diagnostic coverage C cover1
~~~

`file-build` 构建独立的 `file_rq.ko` 与本批 `fixture`。先确认同一构建目录没有活动使用者。`prepare` 和 `file-io` 会用同一主机写锁，不能并行准备。以上命令按实验机权限配置调用 `sudo -n`，使用默认构建批次。不要使用 `--versions` 或 `--late-binding` 的目录。只跑部分场景时可省略无关准备和运行，阶段复算需要完整的成功组。

## 宿主接口与重缺页

先按[实验指引](../../improvements/unpatched-host/results/MEASUREMENTS.md)准备专用 C 批次。用 `evaluation/run.sh file-io BATCH gate C gate` 核对 4 MiB 文件的多版本隔离，再用 `evaluation/run.sh file-io BATCH refault C ref1` 注入错误代次并核对旧根恢复。后者只在专用构建上执行。顺序 pread、只读 mmap 和种子 19 的跳读各恢复两个后继，核对三段内容摘要、文件驻留、回收前后双路 PFN 及实际 DAX 与块读。定向回收仅用于独立诊断，不能在正式图中执行。

Intel EPT 诊断可把阶段 `refault` 换成 `ept`。按当前设备的来源、代次和偏移匹配 `kvm_page_fault`，只计本文件覆盖页。要求有权创建私有 tracefs 实例。`ept-n` 仅允许在 `--host-source off` 中使用，唯一策略改动为 `demand_batch=N`。两者都在每次 guest 读之前核验实值。[实测与限制](../../improvements/unpatched-host/results/ACCEPTANCE.md)

## 4 MiB 计时

在显式的 `--host-source on` 或 `off` 批次中，使用同一份静态 fixture。单独计时时可以只执行 [file-build](../run.sh) 中的 gcc 命令。每种页序用全新绝对目录，分别设置 order 为 pread、mmap、shuffle。示例使用原宿主 B，仅在[定制宿主 K](../../improvements/standard-kvm/results/BASELINE.md)上改用 on。

~~~bash
run="$PWD/evaluation/run.sh"
order=pread
batch=$(sudo -n mktemp -d /data/idax-read-XXXXXXXX)/run
pin=(sudo -n numactl --physcpubind="$(seq -s, 8 2 54)" --membind=0)
sudo -n "$run" init "$batch" --host-source off
sudo -n gcc -O2 -Wall -Werror -static -s evaluation/file_io/fixture.c -lcrypto -o "$batch/fixture"
"${pin[@]}" "$run" prepare "$batch" C django
"${pin[@]}" "$run" file-io "$batch" "time-$order" C "$order"
~~~

[计时代码](timing.py)保持 count_writes=N，不加载逐页模块，不驱逐、不注入错代。写者覆盖中间一页、保存、退出。左后继先读，右后继首次读取时要求文件全驻留。在 guest 端先准备页号表与接收区，再打开文件。单页 pread 或只读 MAP_SHARED 复制满页。独立记录首读、取数、打开、建图、解除映射和关闭、总时长，三段校验在计时外。每次取 1,024 页，乱序与[缺页诊断](refault.py)共用 Random(19) 生成的页号表。

`ept-held` 在原 ept 三组之后加一对 [保留映射的读者](held.py)，用同一进程和只读 VMA 核对驱逐前后 guest PTE、共享页、实际驻留及 EPT。要求有同版 file_rq.ko，外部 ioctl 追踪单独运行。诊断读窗不与 time-* 计时合并。

换核对照用 `--host-source off`。选用[标准预填候选](../setup/README.md#标准-kvm-候选)时，替换 init 的开关，诊断自动校验该构建的 file_rq.ko。仅 EPT 诊断逐窗取 VMM 建议记录。驱逐只针对本次服务 cgroup 与本次封存文件的目标页，仍有驻留时最多再试两次。每次保留请求量、错误和剩余页，最终未到零的窗口不能充当完整重读。完整候选在 held 两个窗口都结束后才在左路执行[并发、硬链接、截断和短读验证](bounds.py)，右路数据保持原样。普通计时不执行这些操作。

筛选 [`--standard-fast`](../setup/README.md#标准-kvm-读与恢复优化) 时先做独立诊断。下例用 `full` 演示，沿用上面的 `run` 和 `pin`。

~~~bash
diag=$(sudo -n mktemp -d /data/idax-read-diag-XXXXXXXX)/run
sudo -n "$run" init "$diag" --standard-fast full
sudo -n "$run" file-build "$diag"
"${pin[@]}" "$run" prepare "$diag" C django
"${pin[@]}" "$run" file-io "$diag" gate C gate
"${pin[@]}" "$run" file-io "$diag" ept-held C ept1
~~~

在 `files/ept1/` 下，`pread.read`、`mmap.read` 和 `shuffle.read` 的各读窗均有三项 guest 计数增量。`already_present`、`single_resolve`、`short_skipped` 分别记录已有映射命中、单页解析和跳过短提示的次数，不能当作完成预填的页数。[EPT 诊断](ept.py)还记录处理目标缺页的 CPU 数，`time_in_state` 可用时附观测窗口内的频率范围，不调频。诊断通过后，按上面的计时示例换成同一模式，每个 `time-*` 另开一批。

单独筛选冷映射时，`--standard-cold file` 仅对新映射提示发出同一有效只读范围的 MADV_WILLNEED。`--standard-cold near` 另对前至多 16 页发标准预填。两者都保持顺序读与原恢复策略，先分别过诊断再单独执行 time-mmap。建议字节、实际驻留和整条 VMM 命令的读量分开统计。不能用建议量代替物理读取量。

## 负载与边界

| 阶段 | 操作与输出 |
| --- | --- |
| `gate`、`main` | 先用 4 MiB 文件验证两个旧根、双后继和孙代。主样例在 512 MiB 非零文件中部用 256 次 1 MiB 缓冲写覆盖，末尾一次 fsync。双后继各读全文件，独立检查左路再改、右路不变、旧根可重读 |
| `requests` | 独立恢复 4 KiB、256 KiB、错开 1 B、新文件、同层两次写、密集零、种子随机、先读后改 Y 和 N。密集零仍要查索引是否含正文 |
| `holes` | 16 MiB 空洞与密集文件的 MAP_SHARED，另有空洞 pwrite。映射写后 msync 和 fsync，保存后单后继校验 |
| `small`、`ranges` | 4、64、512 MiB 中间页局部改、整页改和仅可写打开。M、S 只做 64 MiB 整页改。分支各自探测改页、邻页、远端，包含分散写反例 |
| `cap2`、`cap8`、`cap32` | 通过[本地转制](capacity.py)准备单层 ext4 工作盘，目标 128 MiB。新模板读后封存，32 GiB 另派生八路。准备期只在回环上提供本批内容寻址的 manifest 和配置 |
| `coverage` | 32 GiB 工作盘的 512 MiB 文件，按[实际后备布局](layout.py)生成等页数集中和分散访问，映射存活时读描述符计数 |
| `file-pmem` | 每个测试单独新建下层与 VM。`partial`、`page`、`open` 配独立可写块上层。`cap` 只读整个 128 MiB 下层文件。[guest 脚本](pmem-init.sh)记录设备、挂载、复制、DAX 返回字节和挂载前后内存 |

[生成器](fixture.c)固定种子和版本，按偏移生成输入，预制时仅对本批目标文件给出 DONTNEED。读写均经普通文件，映射输入只读。主样例和对照组分别制作模板，同组每个写者从同一根独立恢复。计数、分支命令、PFN、冻结布局核验会增加成本。调用返回时钟使用 guest 单调时间，保存和派生使用宿主时钟。

批次内 `files/LABEL` 保留图与参考摘要、动作窗口、各分支事件和摘要、稳定页框配对、整组结果与独立 RAM 复核。`pmem/LABEL` 保留 QEMU 串口、内核和模块摘要、挂载、上层分配及解析结果。私有文件含地址或内部标识，不要提交。每轮 VM 退出后检查回执、挂载、进程、设备、打开文件及映射。只在确认本批无引用后清理本批运行层、准备缓存、一次性镜像和诊断构建，保留必要的准备及失败回执。

## 同机读写对照

`evaluation/run.sh file-io BATCH PHASE ARM LABEL` 支持下表。上游 A 用普通 init，集成 C 使用[独立候选](../setup/README.md#同机读写与保存恢复)，先分别 prepare 对应臂的 django 并安装同一份静态 fixture。两种批次不能共用运行目录。每种模式使用独立服务、初始版本和两个同时存活的后继。保存后父机退出，两路依次读取相同页号，校验全部内容和 RAM 代次。

| PHASE | 恢复后的写者 | 两个读者各读 4 MiB |
| --- | --- | --- |
| `time-pread` | 中间一页 | 按页顺序 pread |
| `time-mmap` | 中间一页 | 顺序访问同一只读映射 |
| `time-shuffle` | 中间一页 | 固定乱序 pread |
| `time-write` | 中间 2 MiB 连续 512 次 4 KiB pwrite | 顺序 pread 校验 |
| `time-random` | 相同范围固定乱序 512 次 4 KiB pwrite | 顺序 pread 校验 |

都含一次 fsync，分列写入、同步和总耗时。A 没有 IDAX 来源坐标，不能据此宣称命中相同的宿主页缓存。C 右路开始前必须全部驻留。计时不加载诊断模块，归属和重读仍由独立 gate 与 ept-held 核验。参数、轮次见[同机对照](../../improvements/standard-kvm/results/ACCEPTANCE.md#agentenv-同机小样)。
