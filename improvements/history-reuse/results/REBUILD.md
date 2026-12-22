# Ruff 没改源码，为什么评分还会重建

2026-12-19 · [第二轮探索](../EXPLORATION.md) · [原图](../../../evaluation/workloads/graphs/ruff-patr-long.json) · [写入者回执](../../post-fork-sharing/results/writers/streams.csv)

**这份镜像存在一个足以反复触发 Cargo 重建的缺失输入。** `unicode_names2` 的构建脚本要求跟踪本包内的 `generator/`，镜像把生成器放在另一个包里。同一 VM 中前后两项评分都重写了三份生成物，编译器和链接器也再次写入。即使两次评分之间没有修改源码或恢复 VM，仍具备重建条件。原批未记录 Cargo 判脏日志，不能断言这是唯一原因，或修复后能消除全部写入。

## 哪些命令触发了写入

`g0r0` 已构建 CLI。`g1r0` 和两个直接子根都执行[相同的三项评分](../../../evaluation/workloads/checks.py#L27-L69)。[选择规则](../../../evaluation/workloads/runner/decisions.py#L22-L61)按轮次评分，没有先检查源码是否修改。动作序号从零起，包含录制等待。下表的字节来自工作盘普通文件写成功返回的 `W`，含重写及后来删除的文件。退出码取整条命令。

| 动作 | 原命令或定位 | g1r0 退出码 / B | g2r0 退出码 / B | g2r1 退出码 / B |
| --- | --- | ---: | ---: | ---: |
| TOOL 1、3、5 | 原图各路径 `ops` 的第 1、3、5 号动作 | 1、0、0 / 0 | 0、0、1 / 0 | 0、0、0 / 6,426 |
| SCORE 6 | `cargo build -q --locked --offline -p ruff_cli` 成功后执行原 Python 行为断言 | 1 / 519,886,152 | 1 / 519,901,064 | 0 / 526,931,191 |
| SCORE 7 | `cargo test -q --locked --offline -p ruff_linter --lib -- logical::` | 0 / 530,911,396 | 0 / 296,052,236 | 101 / 302,522,323 |
| SCORE 8 | `git diff --check && ! git diff --quiet HEAD --` 加[固定规则文件](../../../evaluation/workloads/checks.py#L48-L51) | 1 / 675,181 | 1 / 0 | 0 / 0 |

`g2r0` 只查找和阅读代码、样例与快照，最后一次调查退出 1。评分前的三个工具窗口均无成功的普通文件写。`g2r1` 的第 5 号动作改写规则 6,193 B、追加样例 233 B。`g2r0` 三项评分反馈摘要与父根逐项相同，`g2r1` 三项都变了。不能把组合命令退出 1 直接归给编译失败，也不能从退出 101 恢复具体报错。图中保留每个原命令和反馈摘要，未重放、跳过或重排任何检查。

## 从缺失输入到构建产物

1. 按[镜像入口](../../../evaluation/workloads/ruff_image.sh#L15-L47)和图中摘要 `c3fe344b76ff…`，只读核对本机清单与全部 11 层的 SHA-256。前十层无 `vendor/`，末层 `d77270ad8180…` 中 `testbed/.cargo/config.toml` 将依赖指向 `/vendor`。`Cargo.lock` 锁定 `unicode_names2 1.1.0`。其 `build.rs` 第 13–15 行无条件声明跟踪 `build.rs`、`data/`、`generator/`。前两项存在，第三项在所有层都缺失。`/vendor/unicode_names2_generator` 是同级依赖，不能满足包内路径。脚本只往 `OUT_DIR` 生成表，不会补齐该输入。
2. [Rust 1.72.1 锁定的 Cargo](https://github.com/rust-lang/rust/tree/1.72.1/src/tools) 在[包根下解析监测路径](https://github.com/rust-lang/cargo/blob/103a7ff2ee7678d34f34d778614c5eb2525ae9de/src/cargo/core/compiler/fingerprint/mod.rs#L846-L852)。[路径缺失会判脏](https://github.com/rust-lang/cargo/blob/103a7ff2ee7678d34f34d778614c5eb2525ae9de/src/cargo/core/compiler/fingerprint/mod.rs#L1845-L1878)，并[传至依赖它的单元](https://github.com/rust-lang/cargo/blob/103a7ff2ee7678d34f34d778614c5eb2525ae9de/src/cargo/core/compiler/fingerprint/mod.rs#L1122-L1135)。跳过 `CARGO_HOME` 的例外不适用于这份独立的 `/vendor`。[guest shell](../../../evaluation/workloads/runner/vm/guest_shell.py#L339-L355) 与[冻结输入](../../../evaluation/workloads/graphs/ruff.input.json)没有给它设置这个用途。镜像制作时的 `CARGO_HOME` 只用于准备依赖。[Cargo FAQ](https://doc.rust-lang.org/cargo/faq.html#why-is-cargo-rebuilding-my-code) 也明确列出缺失监测路径。
3. 镜像内 `ruff_python_parser` 和 `ruff_linter` 都直接依赖 `unicode_names2`，`ruff_cli` 又依赖启用 `clap` 的 `ruff_linter`。因此 CLI 构建和库测试都涉及这份依赖。两次目标、特性和测试依赖可有差异。未获得原批逐单元编译参数、文件时间戳或运行中每次路径查询的结果。
4. 两个子根共四个 Cargo 窗口里，每次都先观察到同一进程写下表三份输出。随后均有 Cargo 16 B 写的后缀 `e_names2`，及下游解析器、检查器对应后缀。两路 SCORE 6 各有 9 个写文件的 `rustc` 进程，SCORE 7 各有 5 个，四次都另见 1 个 `ld`。后缀只作交叉核对，不能单独证明完整路径或判脏原因。父根两项评分同样出现这三份输出。

| 每个 Cargo 窗口按 inode 和代次合并 | 写入 B | 观察到的操作 | 改名后还写 B |
| --- | ---: | --- | ---: |
| 第一份生成表 | 1,530,100 | N 后写，L 覆盖已有目标，续写 | 6,821 |
| 第二份生成表 | 475,483 | N 后写，L 覆盖已有目标，续写 | 571 |
| 别名表 | 18,470 | 原 inode 截零再写 | 不适用 |

例如 `g2r0` 的 SCORE 6 从动作首条记录算 1，第一份表在 4,453 新建，4,461 首次 `W`，6,325 成功改名，6,729 才出现末次 `W`。这与生成器 `src/lib.rs` 中先改名再退出缓冲写入作用域的实现相符。SCORE 7 又替换两份表，前两份旧 inode 都有截零与释放记录，别名表则在同一代次再次截零。**改名成功也不能当作文件已写完。** [探针](../../../evaluation/checkpoint/probes/probe.c#L241-L297)只在改名时记录来源 inode 和目标是否已存在，未直接记录目标 inode。

## 四根按写入对象核账

从[归因表](../archive/writers.csv)取 `batch=writers`、波次 2 和 3，按 `phase,kind` 求和。每格为父文件任意位置匹配页数 / 本代新写非零整页数。末列为匹配中有直接后继 DAX 需求的页数。按出现次数计，仅用于封层核账。这里的新建指未观测到覆盖已有目标的改名，可能含改名到空位。

| 阶段与对象 | g2r0 | g2r1 | g3r0、g3r1 合计 | 四根合计 | 匹配且后读 |
| --- | ---: | ---: | ---: | ---: | ---: |
| 评分新建 | 69,610 / 101,723 | 31,260 / 104,842 | 75,143 / 210,916 | 176,013 / 417,481 | 2,111 |
| 评分新建后改名替换 | 37,899 / 79,729 | 16,837 / 79,848 | 51,441 / 159,692 | 106,177 / 319,269 | 6,515 |
| 评分原 inode 截断 | 114 / 114 | 114 / 114 | 228 / 228 | 456 / 456 | 16 |
| 工具新建 | 0 / 0 | 0 / 0 | 174 / 4,243 | 174 / 4,243 | 174 |
| 工具原 inode 截断 | 0 / 0 | 0 / 1 | 0 / 2 | 0 / 3 | 0 |
| 归属未知 | 2 / 3 | 2 / 3 | 4 / 4 | 8 / 10 | 0 |
| 合计 | 107,625 / 181,569 | 48,213 / 184,808 | 126,990 / 375,085 | 282,828 / 741,462 | 8,816 |

评分占 282,646 个匹配页。仅看链接器写的非零整页，`g2r0` 的 26,333 页全部属于与父根相等的整文件，`g2r1` 的 26,334 页中没有一页满足这一条件。两路虽触发相似构建，实际产物已分化。若要估算去除这个判脏条件后还剩多少机会，需另案固定原图、记录实际判脏原因与编译参数，再单独改变该条件并逐项复核反馈与副作用。本轮保留原输入，不能把评分写入总量算作可避免的存储开销。

## 只读复核

先按[原批说明](../../post-fork-sharing/results/WRITERS.md#原批复算)解包并核对摘要。以下以 `$writers` 指向包含 `replay/` 的解包目录。在仓库根执行，只打印动作和汇总。原命令保留在原图相应路径的 `ops[index].command`，不在此复制工具正文。

~~~bash
/usr/bin/python3 -B - "$writers" <<'PY'
import csv, json, sys
from pathlib import Path
from evaluation.checkpoint.probes.records import archive
from evaluation.checkpoint.probes.writers import RECORD, writer
from evaluation.workloads import checks
from evaluation.workloads.runner.run import read_graph

base = Path(sys.argv[1]) / "replay/ruff-patr-long/C"
graph = read_graph(Path("evaluation/workloads/graphs/ruff-patr-long.json"))
result = json.loads((base / "result.json").read_bytes())
proof = {r["branch"]: r for r in csv.DictReader(open("improvements/post-fork-sharing/results/writers/streams.csv"))}
for p in [graph["waves"][1]["paths"][0], *graph["waves"][2]["paths"][:2]]:
    name = p["id"]
    assert [o["command"] for o in p["ops"] if o["kind"] == "SCORE"] == checks.stage("ruff")
    meta, data, observed = archive(base, p, result["events"], int(proof[p["parent"]]["cut"]))
    assert all(str(v) == proof[name][k] for k, v in observed.items())
    for op in meta["ops"]:
        lo, hi = (op[k] - meta["start"] for k in ("start", "end"))
        rows = RECORD.iter_unpack(memoryview(data)[lo*RECORD.size:hi*RECORD.size])
        writes, touched, markers, processes = {}, {}, [], set()
        total = 0
        for i, row in enumerate(rows, 1):
            off, n, ino, gen, extra, tag = row
            f = ino, gen
            if chr(tag) in "NTLX":
                touched.setdefault(f, []).append((i, chr(tag), extra, off))
            if tag == ord("@"):
                comm, pid, suffix = writer(row)
            if tag == ord("W"):
                total += n
                processes.add((comm, pid))
                if comm == b"build-script-bu":
                    writes.setdefault(f, []).append((i, n))
                if comm == b"cargo" and n == 16 and suffix == b"e_names2":
                    markers.append(i)
        print(name, op["index"], p["ops"][op["index"]]["status"], total, markers,
              [sum(c == role for c, pid in processes) for role in (b"rustc", b"ld")])
        for f, parts in writes.items():
            rename = next((t for t, k, e, o in touched[f] if k == "L" and e), hi)
            print(touched[f], parts[0][0], parts[-1][0], sum(n for t, n in parts),
                  sum(n for t, n in parts if t > rename))
PY
~~~

镜像独立复核使用本机只读目录 `IDAX_sandbox/runtime/registry/docker/registry/v2/blobs/sha256`。由图的 `input.spec.image.digest` 起，按摘要前两位、完整十六进制摘要、`data` 三段取清单和 `layers[]` 中各层，逐个核对摘要。以 `tar -tzf` 查路径，`tar -xOzf` 读末层中的包清单、锁文件和构建脚本。末层 `vendor/unicode_names2/build.rs` 的 SHA-256 为 `f6cefd7f262a2d88b9be96bb76349c65ba6e17b950bdcf32ebbde71494192aa9`，与该包 `.cargo-checksum.json` 一致。这一步需要原镜像，单有 writers 回执只能核对写入现象。
