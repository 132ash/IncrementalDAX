"""Build the three diagnostic figures from the public tables alone."""

import csv
import sys
from pathlib import Path

import matplotlib as mpl

mpl.use("Agg")
from matplotlib import pyplot as plt

M = 1 << 20
BLUE, ORANGE, INK, TEXT = "#116E96", "#BB4F22", "#162D42", "#40596B"
mpl.rcParams.update(
    {
        "font.family": "Noto Sans CJK JP",
        "font.size": 10,
        "axes.spines.top": False,
        "axes.spines.right": False,
        "axes.spines.left": False,
        "axes.edgecolor": "#BDCCD4",
        "axes.titlelocation": "left",
        "axes.titlepad": 14,
        "axes.titlesize": 12,
        "axes.titleweight": "bold",
        "axes.labelcolor": TEXT,
        "xtick.color": TEXT,
        "ytick.color": TEXT,
        "text.color": INK,
        "xtick.major.size": 0,
        "ytick.major.size": 0,
        "axes.axisbelow": True,
    }
)


def rows(root, name):
    with (root / (name + ".csv")).open() as data:
        return list(csv.DictReader(data))


def panels(title, subtitle):
    fig, axes = plt.subplots(1, 2, figsize=(10, 4.35))
    fig.subplots_adjust(left=0.094, right=0.963, bottom=0.21, top=0.69, wspace=0.31)
    fig.text(0.047, 0.895, title, fontsize=16, weight="bold")
    fig.text(0.047, 0.818, subtitle, color=TEXT)
    for ax in axes:
        ax.grid(axis="y", color="#DAE3EA", linewidth=0.7)
        ax.tick_params(pad=7)
    return fig, axes


def publish(fig, out, note):
    fig.text(0.047, 0.042, note, fontsize=9, color=TEXT)
    fig.savefig(out, dpi=165, metadata={"Software": "IncrementalDAX"})
    plt.close(fig)


def series(ax, values, color, tag, marker="o"):
    line = ax.plot(range(len(values)), values, lw=2.2, marker=marker, markersize=6, color=color, label=tag)
    return line[0]


def copy(root, out):
    data = {(r["system"], int(r["size_MiB"])): r for r in rows(root, "copy") if r["op"] == "partial"}
    fig, axes = panels(
        "只改中间 64 B，文件越大，两条路径的搬运量相差越多",
        "每个点独立恢复或启动一次。纵轴为对数刻度，旧正文和私有正文分别核算。",
    )
    for ax, field, label in zip(
        axes, ("old_read_B", "private_B"), ("从下层读取的旧正文", "新增私有正文"), strict=True
    ):
        ax.set_title(label)
        ax.set_yscale("log", base=2)
        sizes = (4, 64, 512)
        for backend, color, marker in (("Pmem+OvlFS", ORANGE, "s"), ("C", BLUE, "o")):
            values = [int(data[backend, n][field]) for n in sizes]
            series(ax, values, color, backend, marker)
            ax.annotate(
                backend,
                (0, values[0]),
                xytext=(5, 30 if color == ORANGE else 8),
                textcoords="offset points",
                color=color,
                weight="bold",
            )
        ax.set(xlim=(-0.12, 2.15), ylim=(1024, 2048 * M))
        ax.set_xticks(range(3), [f"{n} MiB" for n in sizes])
        ax.set_yticks(
            [4096, 64 << 10, M, 4 * M, 64 * M, 512 * M],
            ["4 KiB", "64 KiB", "1 MiB", "4 MiB", "64 MiB", "512 MiB"],
        )
    publish(
        fig,
        out / "copy.png",
        "横轴为下层文件长度。C 计目标块读及封层来源变化，OverlayFS 计 DAX 读取及 splice 返回字节。仅可写打开也触发整文件复制。",
    )


def metadata(root, out):
    data = {(r["arm"], int(r["disk_GiB"])): r for r in rows(root, "memmap") if r["branch"] == "base"}
    fig, (a, b) = panels(
        "页描述符占用取决于注册范围",
        "左图固定读取 128 MiB。右图固定 32 GiB 工作盘，比较同页数的两种布局和全扫。",
    )
    a.set_title("新模板读后总量  ·  MiB，对数刻度")
    a.set_yscale("log", base=2)
    for arm, color, marker, tag in (
        ("pmem", ORANGE, "s", "virtio-pmem（推算）"),
        ("C", BLUE, "o", "C（读回）"),
    ):
        v = [int(data[arm, i]["descriptor_B"]) / M for i in (2, 8, 32)]
        series(a, v, color, tag, marker)
        a.annotate(
            tag,
            (0, v[0]),
            xytext=(5, 34 if color == ORANGE else 10),
            textcoords="offset points",
            color=color,
            weight="bold",
        )
        for i, n in enumerate(v):
            a.annotate(
                f"{n:.3g}", (i, n), xytext=(0, -16), textcoords="offset points", ha="center", color=color
            )
    a.set(xlim=(-0.13, 2.13), ylim=(1, 1024))
    a.set_xticks(range(3), ["2 GiB", "8 GiB", "32 GiB"])
    a.set_yticks([2, 8, 32, 128, 512], ["2", "8", "32", "128", "512"])
    distances = {r["name"]: r for r in rows(root, "coverage")}
    b.set_title("C 的描述符增量  ·  MiB")
    names = ["compact", "dispersed", "dense", "spread", "scan"]
    counts = [int(distances[i]["descriptor_delta_B"]) / M for i in names]
    loc = [0, 1, 2.55, 3.55, 5.1]
    bars = b.bar(loc, counts, width=0.74, color=[BLUE, ORANGE, BLUE, ORANGE, "#586A81"])
    b.bar_label(bars, labels=[f"{n:.3g}" for n in counts], padding=3, fontsize=9)
    b.set(ylim=(0, 9.5))
    b.set_xticks(
        loc,
        [
            title + "\n" + distances[i]["windows"] + " 个区间"
            for title, i in zip(["514 页", "514 页", "128 MiB", "128 MiB", "全扫"], names, strict=True)
        ],
        fontsize=8,
    )
    publish(
        fig,
        out / "metadata.png",
        "区间按实际后备偏移每 2 MiB 划分。标准 pmem 按注册长度及 64 B 描述符推算。两图仅含 guest 描述符，未核算宿主净内存。",
    )


def times(root, out):
    data = {r["branch"]: r for r in rows(root, "chains") if r["arm"] == "C"}
    fig, axes = panels(
        "连续覆盖 256 MiB 的单次诊断耗时", "C 开启逐页探针，每档仅 1 次。未取得可配对的 Shale 样本。"
    )
    for ax, field, title, color, limit in zip(
        axes,
        ("app_ns", "both_return_ns"),
        ("应用打开至同步关闭  ·  秒", "请求发出至两个后继返回摘要  ·  秒"),
        (BLUE, "#435E8E"),
        (1.25, 7),
        strict=True,
    ):
        ax.set_title(title)
        y = [int(data[k][field]) / 1e9 for k in ("small4", "medium", "writer")]
        bars = ax.bar(range(3), y, width=0.56, color=color)
        ax.bar_label(bars, fmt="%.3f", padding=4)
        ax.set_ylim(0, limit)
        ax.set_xticks(range(3), ["4 KiB", "256 KiB", "1 MiB"])
    publish(
        fig,
        out / "times.png",
        "横轴为单次 pwrite 请求大小。右图含保存、父退出、布局解析、恢复与读回，止于摘要返回。不同模板，不能推断性能拐点。",
    )


if __name__ == "__main__":
    root, out = map(Path, sys.argv[1:])
    out.mkdir(exist_ok=True, parents=True)
    for plot in (copy, metadata, times):
        plot(root, out)
