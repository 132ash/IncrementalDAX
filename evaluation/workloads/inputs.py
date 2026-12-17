"""Pinned Linux/amd64 inputs. The upstream multi-platform indices remain unchanged."""

import json
from pathlib import Path

from evaluation.workloads.runner.events import identity

HERE = Path(__file__).resolve().parent
TASKS = HERE / "tasks"
PLATFORM = {
    "django": "63e2e4d9ac42c73b2504606f895d6030d735885e9c0bacc8a2add11c86166771",
    "ruff": "c3fe344b76ff043245121819e0fc7d0c5594a6c382eafa6ecc8ab7a864a75a67",
}
NAMES = {
    "django": "django__django-16819",
    "ruff": "astral-sh__ruff-7882",
}
# SWE-bench replaces history with a synthetic commit. Pin the original Git tree.
TREES = {
    "django": "89076756b666cc024ec22d81f299400cdf52aaad",
}
RUST_REV = "b243840e4b4980fed84f75bcddf3e5c68e00378a"


def workload(name):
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
    if name == "ruff":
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
        manifest = json.loads((TASKS / task / "manifest.json").read_bytes())
        version = manifest["base_commit"]
        env.update(PATH="/opt/miniconda3/envs/testbed/bin:" + path)
        bootstrap = ['test "$(git -C /testbed rev-parse HEAD^{tree})" = ' + TREES[name]]
    digest = "sha256:" + PLATFORM[name]
    image = dict(
        reference="localhost:15000/opt17/" + name + "@" + digest, digest=digest, digest_type="manifest"
    )
    spec = dict(task_id=task, image=image, memory_mib=8192, vcpu=2, base_commit=version)
    work = dict(spec=spec, env=env, cwd="/testbed", bootstrap=bootstrap)
    return dict(work, input_digest=identity(work))

def image_tasks():
    """Expose exactly the current guest images to the generic preflight."""
    tasks = {}
    for name, task_id in NAMES.items():
        spec = workload(name)["spec"]
        tasks[task_id] = dict(task_id=task_id, image=spec["image"],
                              resources=dict(memory_mib=spec["memory_mib"]))
    return tasks
