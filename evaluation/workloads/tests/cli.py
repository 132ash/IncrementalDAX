"""Exercise the repository entry point with isolated arguments and environment."""
import json
import os
from pathlib import Path
import subprocess

RUN = Path(__file__).resolve().parents[2] / "run.sh"


def cli(cwd, *args):
    return subprocess.run([RUN, *args], cwd=cwd, capture_output=True, text=True,
                          env={"PATH": os.defpath, "PYTHONDONTWRITEBYTECODE": "1"})


def init_target(directory, *options):
    subprocess.run([RUN, "init", directory, *options], check=True)
    return json.loads((directory / "target.json").read_bytes())
