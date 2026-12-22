"""Frozen workload budgets and scoped broker options for compatible builds."""
from pathlib import Path

GRAPHS = Path(__file__).resolve().parents[1] / "graphs"
CAPS = {"ruff-bpo": 30.5, "django-patr": 4, "django-tvcache": 2.25, "ruff-patr-long": 30.5, "xarray-bpo": 30.5}
COMPACT = {"IDAX_HANDOFF_COMPACT": "on"}
