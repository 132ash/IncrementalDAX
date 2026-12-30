"""Run the guest stream fixture with each cumulative standard-KVM read policy."""
from pathlib import Path
import shutil
import subprocess

import pytest

from evaluation.checkpoint.files.refault import page_order

TESTS = Path(__file__).resolve().parent
SOURCE = TESTS.parents[2] / "idaxfs/linux/idax"
STANDARD = SOURCE / "standard-kvm"
GCC = ["gcc", "-std=c11", "-O2", "-Wall", "-Wextra", "-Werror"]

# Model one mutation immediately after observing a selected stream or epoch.
INTERLEAVE = r"""
static u64 *interleave;
#undef READ_ONCE
#define READ_ONCE(x) ({                                           \
    __typeof__(x) observed = (x);                                 \
    if (sizeof(x) == sizeof(*interleave) &&                        \
        interleave == (void *)&(x)) {                              \
        ++*interleave;                                             \
        interleave = NULL;                                         \
    }                                                              \
    observed;                                                      \
})
#include "drivers/block/idax/standard_stream.inc"
"""


def compile_guest(root, source, name, *options):
    binary = root / name
    subprocess.run([*GCC, *options, TESTS / source, "-o", binary], check=True)
    return binary


def patched_sources(root, *patches):
    dest = root / "drivers/block/idax"
    dest.mkdir(parents=True)
    # guest.patch and report.patch leave the selected contexts unchanged.
    for name in ("native_catalog.inc", "native_block.inc"):
        shutil.copy(SOURCE / name, dest)
    if "window" in patches:
        shutil.copy(SOURCE / "native_cache.c", dest)
    for name in ("standard_stream.inc", "standard_stream.h"):
        shutil.copy(STANDARD / name, dest)
    for patch in patches:
        subprocess.run(["patch", "--batch", "--forward", "--fuzz=0", "-p1",
                        "-i", STANDARD / f"{patch}.patch"], cwd=root, check=True)
    return dest


def test_guest_stream(tmp_path):
    binary = compile_guest(tmp_path, "guest_stream.c", "stream", "-I", STANDARD)
    subprocess.run([binary], input=" ".join(map(str, page_order("shuffle"))), text=True, check=True)


@pytest.fixture(scope="module")
def guest(tmp_path_factory):
    root = tmp_path_factory.mktemp("fast-guest")
    dest = patched_sources(root, "fast")
    return compile_guest(root, "guest_modes.c", "fast", "-I", dest)


@pytest.mark.parametrize("mode", ["0", "1", "2", "3"],
                         ids=["original", "metadata", "short-runs", "both"])
def test_fast_guest(guest, mode):
    subprocess.run([guest, mode], input=" ".join(map(str, page_order("shuffle"))),
                   text=True, check=True)


@pytest.fixture(scope="module")
def sequential_guest(tmp_path_factory):
    root = tmp_path_factory.mktemp("sequential-guest")
    dest = patched_sources(root, "fast", "sequential")
    (root / "standard_stream.inc").write_text(INTERLEAVE)
    return compile_guest(root, "guest_modes.c", "seq", "-I", root, "-I", dest, "-DTEST_SEQUENTIAL")


@pytest.mark.parametrize("order", ["pread", "shuffle"])
@pytest.mark.parametrize("installed", [False, True], ids=["missing", "installed"])
def test_sequential_guest(sequential_guest, order, installed):
    subprocess.run([sequential_guest, str(int(installed)), str(int(order == "pread"))],
                   input=" ".join(map(str, page_order(order))), text=True, check=True)


@pytest.fixture(scope="module")
def patched_window(tmp_path_factory):
    root = tmp_path_factory.mktemp("window-guest")
    dest = patched_sources(root, "fast", "sequential", "window")
    catalog = (dest / "native_catalog.inc").read_text()
    helpers = catalog[catalog.index("static unsigned int standard_window_span"):
                      catalog.index("static int catalog_activate_range")]
    (root / "window.h").write_text(helpers)
    (root / "standard_stream.inc").write_text(INTERLEAVE)
    compile_guest(root, "guest_window.c", "bounds", "-I", root, "-I", dest)
    compile_guest(root, "guest_modes.c", "sequential", "-I", root, "-I", dest,
                  "-DTEST_SEQUENTIAL", "-DTEST_WINDOW")
    return root


def test_window_ownership(patched_window):
    subprocess.run([patched_window / "bounds"], check=True, cwd=patched_window)


@pytest.mark.parametrize("order", ["pread", "shuffle"])
@pytest.mark.parametrize("installed", [False, True])
def test_window_demand(patched_window, order, installed):
    subprocess.run([patched_window / "sequential", str(int(installed)), str(int(order == "pread"))],
                   input=" ".join(map(str, page_order(order))), text=True, check=True, cwd=patched_window)
