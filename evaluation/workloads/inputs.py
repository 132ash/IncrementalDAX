"""Pinned Linux/amd64 inputs. The upstream multi-platform indices remain unchanged."""

import json
from pathlib import Path

from evaluation.workloads.runner.events import identity

HERE = Path(__file__).resolve().parent
TASKS = HERE / "tasks"
PLATFORM = {
    "django": "63e2e4d9ac42c73b2504606f895d6030d735885e9c0bacc8a2add11c86166771",
    "ruff": "c3fe344b76ff043245121819e0fc7d0c5594a6c382eafa6ecc8ab7a864a75a67",
    "xarray": "b2c1df8ab4a1a4396a27e6123a7d746bd37c592f85d2642e67a0dde1f2adde8b",
    "hf": "7c68ab663bba69da11227d1fd337537dc3cd7766503aaeeadde10ca7515483b3",
    "c4": "1dad534453ffa0239165947b64bf9eb78ae1ed7ffde7c15d7f3c9977fdfcc32f",
    "sqlite": "0511a0083d4ce0d559b6ccda21d276626951dc380ae3e7144288138c611e5171",
    "tokens": "9823fbc279a170f1c31f1ff7498220a4efd7d22dbb2de1b94a450d16d7e39727",
    "retail": "53613e033dbc881957c971f8c574569c4f7d9de0a9b26a9ca45c55701b305794",
    "maven": "a061318aac350cac86bed3dce42a14bb8eb90f2d581028880b395fdc334f3618",
}
NAMES = {
    "django": "django__django-16819",
    "ruff": "astral-sh__ruff-7882",
    "xarray": "pydata__xarray-6992",
    "hf": "hf-model-inference",
    "c4": "reshard-c4-data",
    "sqlite": "SQLite_494",
    "tokens": "count-dataset-tokens",
    "retail": "dbt-retail",
    "maven": "apache__logging-log4j2@204d8251295dfa816b9b28d8d9cfaebab500f415",
}
# These tasks are versioned by their immutable offline input, not a Git checkout.
OFFLINE = {
    "hf": ("hf-model-inference", "/app", "test -s /opt/asb-input/model.safetensors && test ! -e classifier.pt"),
    "c4": ("reshard-c4-data", "/app", "test -d /app/c4_sample"),
    "sqlite": ("sqlite-494", "/workspace", "test -s /opt/db/european_football_2_template.sqlite"),
    "tokens": ("count-dataset-tokens", "/app",
               "test -s /opt/offline-cache/train-00000-of-00001.parquet && test -d /opt/offline-cache/wheels"),
    "retail": ("dbt-retail", "/app/dbt_models_duckdb", "test -s /app/database/retail.duckdb"),
    "maven": ("apache-logging-log4j2", "/data/project/" + NAMES["maven"],
              "test -s /opt/offline-cache/m2-repo.tar && test -s /opt/offline-cache/java-17.0.14-zulu.tar"),
}
# SWE-bench replaces history with a synthetic commit. Pin the original Git tree.
TREES = {
    "django": "89076756b666cc024ec22d81f299400cdf52aaad",
    "xarray": "7ac08be3eedce4cec37be5e6bec7835654ec3815",
}
RUST_REV = "b243840e4b4980fed84f75bcddf3e5c68e00378a"


# Legacy graphs include both values in their immutable input digest.
LEGACY_GUEST = (2, 8192)
ROLLOUT_GUEST = (1, 4096)


def workload(name, *, memory_mib=LEGACY_GUEST[1], vcpu=LEGACY_GUEST[0]):
    task = NAMES[name]
    version = RUST_REV
    env = dict(
        PYTHONHASHSEED="0",
        OPENBLAS_NUM_THREADS="1",
        OMP_NUM_THREADS="1",
        PIP_NO_INDEX="1",
        MPLBACKEND="Agg",
        MPLCONFIGDIR="/tmp/mpl",
        TZ="UTC",
        PYTEST_ADDOPTS="--color=no",
        COLUMNS="100",
        GIT_PAGER="cat",
    )
    path = "/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
    repository = "opt17/" + name
    cwd = "/testbed"
    if name in OFFLINE:
        repo, cwd, condition = OFFLINE[name]
        repository = "pilot/" + repo
        version = None
        bootstrap = ["cd " + cwd + " && " + condition]
        env.update(PATH=path, LANG="C.UTF-8", LC_ALL="C.UTF-8")
        if name == "hf":
            env.update(HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1", TOKENIZERS_PARALLELISM="false",
                       MKL_NUM_THREADS="1")
    elif name == "xarray":
        repository = "idax/xarray-6992"
        version = "45c0a114e2b7b27b83c9618bc05b36afac82183c"
        env = dict(PATH="/opt/miniconda3/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
                   HOME="/root", LANG="C.UTF-8", LC_ALL="C.UTF-8", TZ="Etc/UTC", TERM="dumb",
                   PIP_NO_CACHE_DIR="0", PYTHONHASHSEED="0", OPENBLAS_NUM_THREADS="1", OMP_NUM_THREADS="1")
        bootstrap = ['cd /testbed && test "$(git rev-parse HEAD)" = ' + version +
                     ' && test "$(git rev-parse HEAD^{tree})" = ' + TREES[name]]
    elif name == "ruff":
        env.update(
            PATH="/opt/rust/bin:" + path,
            CARGO_NET_OFFLINE="true",
            RAYON_NUM_THREADS="2",
            CARGO_BUILD_JOBS="2",
            CARGO_PROFILE_DEV_DEBUG="0",
            CARGO_PROFILE_TEST_DEBUG="0",
            CARGO_TERM_COLOR="never",
            RUST_TEST_THREADS="1",
            INSTA_UPDATE="no",
        )
        bootstrap = ['cd /testbed && test ! -e target && test "$(git log -1 --format=%s)" = ' + version]
    else:
        manifest = json.loads((TASKS / name / task / "manifest.json").read_bytes())
        version = manifest["base_commit"]
        env.update(PATH="/opt/miniconda3/envs/testbed/bin:" + path)
        bootstrap = ['test "$(git -C /testbed rev-parse HEAD^{tree})" = ' + TREES[name]]
    digest = "sha256:" + PLATFORM[name]
    image = dict(
        reference="localhost:15000/" + repository + "@" + digest, digest=digest, digest_type="manifest"
    )
    spec = dict(task_id=task, image=image, memory_mib=memory_mib, vcpu=vcpu, base_commit=version)
    work = dict(spec=spec, env=env, cwd=cwd, bootstrap=bootstrap)
    return dict(work, input_digest=identity(work))


def rollout_workload(name):
    cpu, mib = ROLLOUT_GUEST
    return workload(name, vcpu=cpu, memory_mib=mib)


def recorded_workload(graph):
    """Reconstruct only known inputs. The batch digest also pins the exact profile."""
    name = graph["task"]
    if graph.get("source", graph).get("protocol") and guest_size(graph["input"]["spec"]) == ROLLOUT_GUEST:
        return rollout_workload(name)
    return workload(name)


def guest_size(spec):
    return spec["vcpu"], spec["memory_mib"]


def image_tasks():
    """Expose exactly the current guest images to the generic preflight."""
    tasks = {}
    for name, task_id in NAMES.items():
        spec = workload(name)["spec"]
        tasks[task_id] = dict(task_id=task_id, image=spec["image"],
                              resources=dict(memory_mib=spec["memory_mib"]))
    return tasks
