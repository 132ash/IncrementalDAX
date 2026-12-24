"""Run the candidate's guest C range checks with deterministic interleavings."""
from pathlib import Path
import subprocess

from evaluation.checkpoint.files.refault import page_order


def test_guest_stream(tmp_path):
    path = Path(__file__).resolve()
    candidate = path.parents[3] / "idaxfs/linux/idax/standard-kvm"
    check = tmp_path / "stream"
    subprocess.run(["gcc", "-std=c11", "-O2", "-Wall", "-Wextra", "-Werror", "-I", candidate,
                    path.with_name("guest_stream.c"), "-o", check], check=True)
    order = " ".join(map(str, page_order("shuffle")))
    subprocess.run([check], input=order, text=True, check=True)
