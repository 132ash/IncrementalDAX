"""Guest without the ftrace event/graph engine. Keep tracepoints for file_rq."""
from pathlib import Path
import shutil
import subprocess

from . import combined_build, fast_build, next_build, report_build, sequential_build, sparse_build
from . import standard_build, tuned_build
from .next_build import ROOT, manifest

NAME = "standard-kvm-lean"
# Raw tracepoints and ftrace event formatting share Linux build rules.
# Keep hook definitions and omit only the event/perf/BPF formatting backends.
RAW_HOOKS = {
    "drivers/block/Kconfig": ("config IDAX\n", "config IDAX\n\tselect TRACEPOINTS\n"),
    "include/trace/define_trace.h": ("#ifdef TRACEPOINTS_ENABLED",
                                     "#if defined(TRACEPOINTS_ENABLED) && defined(CONFIG_EVENT_TRACING)"),
    "drivers/base/Makefile": ("obj-$(CONFIG_TRACING)\t+= trace.o", "obj-$(CONFIG_TRACEPOINTS)\t+= trace.o"),
    "drivers/misc/mei/Makefile": ("mei-$(CONFIG_EVENT_TRACING) += mei-trace.o",
                                  "mei-$(CONFIG_TRACEPOINTS) += mei-trace.o"),
}
CONFIG_SHA256 = "71b8042cc2aae4728ddefc1de847585462057c4490f1919a828a742adc8eca0e"
DISABLE = ("FTRACE", "DEBUG_STACK_USAGE", "DEBUG_ENTRY")
REQUIRE = ("TRACEPOINTS", "KPROBES", "KRETPROBES", "IDAX", "PAGE_REPORTING", "IKCONFIG_PROC")


def sources():
    _, combined, inputs, flags, parts = tuned_build.sources()
    path, base = combined_build.installed(combined, inputs, flags, set(parts))
    extra = {str(p.relative_to(ROOT.parent)): manifest.file_sha256(p)
             for p in (Path(__file__).resolve(), *(standard_build.TREE / name for name in RAW_HOOKS),
                       standard_build.TREE / "scripts/config", next_build.GUEST / ".config")}
    return path, base, inputs | extra, dict(flags, build=NAME, lean=True), (combined,)


def configure(tree, out):
    for name, (old, new) in RAW_HOOKS.items():
        target = tree / name
        text = target.read_text()
        if text.count(old) != 1:
            raise ValueError("unexpected guest tracepoint configuration " + name)
        target.write_text(text.replace(old, new))
    out.mkdir()
    config = out / ".config"
    shutil.copy2(next_build.GUEST / ".config", config)
    args = [arg for key in DISABLE for arg in ("--disable", key)]
    subprocess.run([tree / "scripts/config", "--file", config, *args,
                    "--set-val", "SERIAL_8250_RUNTIME_UARTS", "1"], check=True)
    subprocess.run(["make", "-s", "-C", tree, f"O={out}", "olddefconfig"], check=True)
    options = set(config.read_text().splitlines())
    if (any(f"CONFIG_{k}=y" in options for k in (*DISABLE, "DYNAMIC_FTRACE", "EVENT_TRACING"))
            or any(f"CONFIG_{k}=y" not in options for k in REQUIRE)
            or "CONFIG_SERIAL_8250_RUNTIME_UARTS=1" not in options):
        raise ValueError("unexpected guest kernel configuration")
    return manifest.file_sha256(config)


def kernel(work, _base):
    tree, out = work / "vendor/linux", work / "kernel"
    shutil.copytree(standard_build.TREE, tree, symlinks=True, ignore=shutil.ignore_patterns(".git"))
    for name in fast_build.STREAM_FILES:
        shutil.copy2(standard_build.GUEST / name, tree / "drivers/block/idax")
    for patch in (standard_build.GUEST / "guest.patch", fast_build.GUEST_PATCH,
                  sequential_build.PATCH, report_build.PATCH):
        standard_build.apply(tree, patch)
    digest = configure(tree, out)
    print("lean config", digest, flush=True)
    for goal in ("vmlinux", "modules_prepare"):
        subprocess.run(["make", "-s", "-j76", "-C", tree, f"O={out}", goal], check=True)
    if digest != CONFIG_SHA256 or manifest.file_sha256(out / ".config") != digest:
        raise ValueError("guest kernel configuration drift")
    shutil.copy2(out / "vmlinux.symvers", out / "Module.symvers")
    previous = next_build.BUILD, next_build.GUEST
    try:
        next_build.BUILD, next_build.GUEST = work, out
        next_build.file_rq()
    finally:
        next_build.BUILD, next_build.GUEST = previous


if __name__ == "__main__":
    sparse_build.install(NAME, sources, kernel, {"kernel"})
