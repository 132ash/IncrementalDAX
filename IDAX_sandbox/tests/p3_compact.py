#!/usr/bin/env python3
"""Run in the owned Phase-4 nested lab; reuse its exact native/DAX stack."""
from pathlib import Path
import sys
sys.path.insert(0,str(Path('/host/improvements/fork_compact/experiment/scripts')))
from compact import correctness
correctness()
