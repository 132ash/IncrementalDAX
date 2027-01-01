"""Pinned Linux/amd64 inputs. The upstream multi-platform indices remain unchanged."""

from evaluation.workloads.runner.events import identity

PLATFORM = {
    "xarrayclean": "2eebb6b3aa75868bbe3d9a5df1bd2fd678306ad73e99e0a7e25984befe11be8e",
    "pdf": "34d357e1c46b8b094927cc9c00fefb3a68d355e36afa48005fe5fa8c6bd6f525",
    "cython": "7c1175dcfed55863ed5c7ff3ab240c598bad3b3db47110909a0f9029da62a725",
    "fasttext": "e0e41306158b72772c55870278ab7193c5edfecb76241895fd65695d8b76de29",
    "c4": "1dad534453ffa0239165947b64bf9eb78ae1ed7ffde7c15d7f3c9977fdfcc32f",
    "maven": "a061318aac350cac86bed3dce42a14bb8eb90f2d581028880b395fdc334f3618",
}
NAMES = {
    "xarrayclean": "pydata__xarray-6992",
    "pdf": "mozilla__pdf.js-20957",
    "cython": "build-cython-ext",
    "fasttext": "train-fasttext",
    "c4": "reshard-c4-data",
    "maven": "apache__logging-log4j2@204d8251295dfa816b9b28d8d9cfaebab500f415",
}
# These tasks are versioned by their immutable offline input, not a Git checkout.
OFFLINE = {
    "pdf": ("mozilla-pdfjs-20957", "/testbed", "test ! -e node_modules && test -d /opt/offline-cache/npm-cache/_cacache"),
    "cython": ("build-cython-ext", "/app", "test ! -e pyknotid && test -d /opt/offline-cache/wheels"),
    "fasttext": ("train-fasttext", "/app", "test -s data/train-00000-of-00001.parquet "
                 "&& test -s data/test-00000-of-00001.parquet && test -x /usr/local/bin/fasttext && test ! -e model.bin"),
    "c4": ("reshard-c4-data", "/app", "test -d /app/c4_sample"),
    "maven": ("apache-logging-log4j2", "/data/project/" + NAMES["maven"],
              "test -s /opt/offline-cache/m2-repo.tar && test -s /opt/offline-cache/java-17.0.14-zulu.tar"),
}
# SWE-bench replaces history with a synthetic commit. Pin the original Git tree.
TREES = {
    "xarray": "7ac08be3eedce4cec37be5e6bec7835654ec3815",
}


# Legacy graphs include both values in their immutable input digest.
LEGACY_GUEST = (2, 8192)
ROLLOUT_GUEST = (1, 4096)


def workload(name, *, memory_mib=LEGACY_GUEST[1], vcpu=LEGACY_GUEST[0]):
    task = NAMES[name]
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
    cwd = "/testbed"
    if name in OFFLINE:
        repo, cwd, condition = OFFLINE[name]
        repository = "pilot/" + repo
        version = None
        bootstrap = ["cd " + cwd + " && " + condition]
        env.update(PATH=path, LANG="C.UTF-8", LC_ALL="C.UTF-8")
        if name == "pdf":
            version = "484518614d75c1ac1f1a8db41c943774b5231de6"
            bootstrap.append('test "$(git -C /testbed rev-parse HEAD)" = ' + version)
            env.update(npm_config_cache="/opt/offline-cache/npm-cache", npm_config_offline="true",
                       npm_config_audit="false", npm_config_fund="false")
        if name == "cython":
            version = "441c807dbec2ee32e1da572e24e58d52a4eb7afa"
            bootstrap.append('test "$(git -C /opt/offline-cache/pyknotid.git rev-parse refs/tags/0.5.3)" = ' + version)
            env.update(PIP_FIND_LINKS="/opt/offline-cache/wheels")
    else:
        repository = "idax/xarray-clean"
        version = "45c0a114e2b7b27b83c9618bc05b36afac82183c"
        env = dict(PATH="/opt/miniconda3/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
                   HOME="/root", LANG="C.UTF-8", LC_ALL="C.UTF-8", TZ="Etc/UTC", TERM="dumb",
                   PIP_NO_CACHE_DIR="0", PYTHONHASHSEED="0", OPENBLAS_NUM_THREADS="1", OMP_NUM_THREADS="1")
        bootstrap = ['cd /testbed && test "$(git rev-parse HEAD)" = ' + version +
                     ' && test "$(git rev-parse HEAD^{tree})" = ' + TREES["xarray"]]
        bootstrap.append('cd /testbed && test "$(git rev-list --all --count)" = 1'
                         ' && test "$(git rev-parse --is-shallow-repository)" = true'
                         ' && test -z "$(git status --short)"')
        bootstrap.append('test -z "$(find /opt/miniconda3/pkgs -maxdepth 1 -iname xarray-\\* -print -quit)"')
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
