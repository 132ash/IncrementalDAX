"""Draw measured rates and paired graph latency. Incomplete levels have no y-value."""
from tempfile import TemporaryDirectory
import os


def figure(rows, path):
    with TemporaryDirectory() as config:
        os.environ["MPLCONFIGDIR"] = config
        import matplotlib as mpl
        mpl.use("Agg")
        from matplotlib import pyplot as plt

    mpl.rcParams.update({"font.size": 9, "pdf.fonttype": 42, "axes.spines.top": False, "axes.spines.right": False})
    fig, axes = plt.subplots(1, 2, figsize=(9, 3.7), layout="constrained")
    marks = [("A", "AgentENV", "#b85c21", "o"), ("S", "Base-DAX", "#496786", "s"),
             ("I", "IDAX", "#00866c", "^")]
    for i, (system, label, color, marker) in enumerate(marks):
        pts = sorted((r for r in rows if r["system"] == system), key=lambda r: r["n"])
        valid = [r for r in pts if r["passed"]]
        end = valid[-1] if valid else None
        legend = f"{label}   Nmax = {end['n'] if end else '–'}"
        for ax, key in zip(axes, ("graphs_hour", "graph_p95_ratio")):
            complete = [r for r in pts if r[key] is not None]
            ax.plot([r["n"] for r in complete], [r[key] for r in complete], color=color, marker=marker,
                    lw=1.6, ms=4, label=legend)
            if end:
                ax.scatter(end["n"], end[key], s=85, edgecolor=color, facecolors="none", zorder=4)
            for r in pts:
                if r[key] is None:
                    ax.text(r["n"], .96 - .06*i, r["outcome"], transform=ax.get_xaxis_transform(),
                            color=color, ha="center", va="top", fontsize=7)
        if end:
            axes[1].plot([], [], color=color, marker=marker, label=f"{label}   {end['vm_peak']} VMs")
    axes[1].axhline(2, linestyle="--", lw=1, c="#6b7280")
    for ax, title, unit in zip(axes, ("Effective throughput", "Graph latency at P95"),
                               ("Graphs per hour", "Slowdown relative to N = 1 (×)")):
        ax.set_title(title, loc="left", weight="bold")
        ax.set(xlabel="Concurrent graphs (N)", ylabel=unit)
        ax.set_xticks(sorted({r["n"] for r in rows}))
        ax.set_ylim(bottom=0, top=ax.get_ylim()[1]*1.2)
        ax.grid(axis="y", alpha=.22)
        ax.set_axisbelow(True)
        handles, labels = ax.get_legend_handles_labels()
        keep = [j for j, s in enumerate(labels) if ("Nmax" in s) == (ax is axes[0])]
        ax.legend([handles[j] for j in keep], [labels[j] for j in keep], frameon=False,
                  loc="upper left", fontsize=8, title=None if ax is axes[0] else "Peak live VMs at Nmax")
    fig.savefig(path, metadata={"CreationDate": None})
    plt.close(fig)
