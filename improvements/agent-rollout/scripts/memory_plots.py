"""Draw the two measured memory.current traces per graph from the sealed receipts."""
from pathlib import Path
import sys

from evaluation.workloads.runner.events import check
from evaluation.workloads.runner.waves import curve
from .audit import CAPS, ORDER, digest, pair, rows
from .summary import table

TITLES = {"xarray-bpo": "Xarray BPO", "django-patr": "Django PATR",
          "django-tvcache": "Django TVCache", "ruff-bpo": "Ruff BPO",
          "ruff-patr-long": "Ruff PATR · long"}
COLORS = {"A": ("#1261a0", "#d9ebfa", "#b9d9f3"), "C": ("#bc4c0b", "#ffead6", "#fad0aa")}


def draw(name, runs, receipts, out):
    import matplotlib.pyplot as plt
    from matplotlib.ticker import MaxNLocator

    fig = plt.figure(figsize=(11, 4.5))
    ax = fig.add_axes([.085, .305, .885, .54])
    bands = fig.add_axes([.085, .165, .885, .12], sharex=ax)
    limit = CAPS[name]
    xmax = 1.015 * max(run["r"]["elapsed_ns"] for run in runs.values()) / 1e9
    peak = max(run["r"]["memory_peak_bytes"] for run in runs.values()) / 2**30
    ymax = 1.09 * (limit if limit <= 1.2 * peak else peak)
    ax.set(xlim=(0, xmax), ylim=(0, ymax), ylabel="Memory (GiB)")
    ax.tick_params(labelbottom=False)
    ax.yaxis.set_major_locator(MaxNLocator(nbins=6))
    ax.grid(axis="y", color="#dbe3eb", lw=.8)
    bands.set(ylim=(0, 2), yticks=[1.5, .5], yticklabels=["A waves", "C waves"], xlabel="Elapsed time (s)")
    bands.xaxis.set_major_locator(MaxNLocator(nbins=10, steps=[1, 2, 2.5, 5, 10]))
    for panel in (ax, bands):
        panel.spines[:].set_visible(False)
        panel.tick_params(length=0, pad=6, colors="#374b61")
        panel.grid(axis="x", color="#e9eef4", lw=.7)
        panel.set_axisbelow(True)

    has_scans = False
    for arm, row in (("A", 1), ("C", 0)):
        data = runs[arm]
        folder, r = data["folder"], data["r"]
        path = folder / "monitor/host-timeseries.jsonl"
        ref = receipts[name, arm]
        check(digest(path) == ref["series_sha256"] and digest(folder / "result.json") == ref["result_sha256"],
              "receipts differ from published run")
        ts, memory, scans = curve(rows(path), r["rollout_start_monotonic_ns"], r["elapsed_ns"])
        color, light, dark = COLORS[arm]
        label = "A · AgentENV" if arm == "A" else "C · IDAX"
        ax.plot(ts, memory, lw=1.85, color=color, label=f"{label}   {ts[-1]:.2f} s")
        ax.scatter(ts[-1], memory[-1], s=42, color=color, edgecolor="white", zorder=4)
        for w in data["waves"]:
            left, width = w["begin"]/1e9, (w["end"]-w["begin"])/1e9
            bands.barh(row+.5, width, left=left, height=.86, color=light if w["wave"] % 2 else dark)
            if width > .025*xmax:
                bands.text(left+width/2, row+.5, str(w["wave"]), ha="center", va="center", color="#182f47")
        if scans:
            bands.vlines(scans, row+.81, row+.94, color="#773d94", lw=1.1)
            has_scans = True

    if limit <= ymax:
        ax.axhline(limit, color="#596573", lw=1.2, ls=(0, (4, 3)), zorder=1)
    fig.text(.04, .925, TITLES[name], fontsize=15, weight="bold", color="#182f47", va="center")
    fig.legend(loc="center", bbox_to_anchor=(.545, .925), ncol=2, frameon=False, handlelength=2)
    fig.text(.97, .925, f"Limit   {limit:g} GiB", ha="right", va="center", color="#465569")
    if has_scans:
        fig.text(.97, .038, "▏ pgscan increased", color="#773d94", ha="right")
    fig.savefig(out / (name + ".png"), dpi=150)
    plt.close(fig)


def main(root, out):
    import matplotlib as mpl

    out.mkdir()
    receipts = {(r["graph"], r["arm"]): r for r in table("receipts")}
    with mpl.rc_context({"path.simplify": False, "font.size": 11, "axes.labelcolor": "#374b61"}):
        for name in ORDER:
            draw(name, pair(root, name), receipts, out)


if __name__ == "__main__":
    main(Path(sys.argv[1]), Path(sys.argv[2]))
