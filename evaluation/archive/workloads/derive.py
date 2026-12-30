"""Reconstruct the four offline schedules and compare them byte-for-byte with the frozen graphs."""
import argparse
from pathlib import Path

from evaluation.workloads.tasks.django import legacy as django
from evaluation.workloads.tasks.ruff import legacy as ruff
from evaluation.workloads.tasks.xarray import legacy as xarray
from evaluation.workloads.inputs import workload
from evaluation.workloads.runner.engine import validate
from evaluation.workloads.runner.events import canonical, check
from evaluation.workloads.runner.policy import GRAPHS


def export(target):
    graphs = {
        "django-bpo": django.derive(),
        "ruff-tvcache": ruff.derive(),
        "xarray-patr": xarray.derive("patr"),
        "xarray-tvcache": xarray.derive("tvcache"),
    }
    # Finish every reference check before creating the output directory.
    files = {}
    for name, graph in graphs.items():
        validate(graph)
        check(graph["input"] == workload(graph["task"]), f"changed workload for {name}")
        files[name] = canonical(graph) + b"\n"
        check(files[name] == (GRAPHS / f"{name}.json").read_bytes(), f"changed frozen graph {name}")

    target.mkdir(parents=True, exist_ok=False)
    for name, data in files.items():
        with (target / f"{name}.json").open("xb") as stream:
            stream.write(data)
        print(name, graphs[name]["digest"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="New output directory")
    export(parser.parse_args().output)
