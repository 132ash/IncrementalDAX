"""Workload identities; resource defaults are budgets, not measurements."""

GROUPS = {
    "A": ["pydata__xarray-6992", "prettier__prettier-6604", "sphinx-doc__sphinx-7590"],
    "B1": ["large-scale-text-editing", "reshard-c4-data", "apache__logging-log4j2",
           "hf-model-inference", "mozilla__pdf.js-20957", "train-fasttext", "SQLite_494"],
    "B2": ["count-dataset-tokens", "build-cython-ext", "compile-compcert",
           "django__django-16819", "matplotlib__matplotlib-24177"],
    "C": ["caffe-cifar-10", "duckdb__duckdb-23413", "write-compressor", "build-pov-ray"],
}
LEGACY = {"pydata__xarray-6992": "xarray-6992-rl-fork", "prettier__prettier-6604": "prettier-6604-rl-fork",
          "sphinx-doc__sphinx-7590": "sphinx-7590-rl-fork"}
SWE = GROUPS["A"] + GROUPS["B2"][-2:]
REPOLAUNCH = ["mozilla__pdf.js-20957", "duckdb__duckdb-23413"]
TERMINAL = [t for group in GROUPS.values() for t in group if t not in SWE + REPOLAUNCH + ["apache__logging-log4j2", "SQLite_494"]]
LANGUAGES = {
    "prettier__prettier-6604": ["JavaScript", "TypeScript"],
    "mozilla__pdf.js-20957": ["JavaScript"], "apache__logging-log4j2": ["Java", "Shell"],
    "large-scale-text-editing": ["Vim", "Shell"], "compile-compcert": ["OCaml", "Coq", "C"],
    "build-cython-ext": ["Python", "Cython", "C"], "caffe-cifar-10": ["C++", "Python", "Shell"],
    "duckdb__duckdb-23413": ["C++", "CMake"], "write-compressor": ["C", "Rust"],
    "build-pov-ray": ["C", "C++"],
}


def benchmark(task):
    if task == "SQLite_494":
        return "BIRD-CRITIC-1.0-SQLite"
    if task in REPOLAUNCH:
        return "RepoLaunch"
    if task == "apache__logging-log4j2":
        return "EnvBench (JVM)"
    if task == "prettier__prettier-6604":
        return "SWE-PolyBench"
    if task == "sphinx-doc__sphinx-7590":
        return "SWE-bench"
    return "SWE-bench Verified" if task in SWE else "Terminal-Bench 2.1"
