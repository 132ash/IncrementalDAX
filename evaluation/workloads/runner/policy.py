"""Frozen workload budgets and scoped broker options for compatible builds."""
from pathlib import Path

GRAPHS = Path(__file__).resolve().parents[1] / "graphs"
DELIVERY = GRAPHS / "sessions/c4-delivery.json"
SMOKE = GRAPHS / "sessions/maven-offline-smoke.json"
EXPLORATION = GRAPHS / "explore"
EXPLORE_TASKS = ("c4", "sqlite", "hf", "tokens", "retail", "maven")
EXPLORE_STRATEGIES = ("explore-bpo", "explore-tvcache", "explore-patr")
EXPLORE_CAPS = {f"{t}-{s}": 12 for t in EXPLORE_TASKS for s in EXPLORE_STRATEGIES}
AGENT_DIR = GRAPHS / "agent"
AGENT_TASKS = (*EXPLORE_TASKS, "django", "xarray")
AGENT_WIDTHS = {"agent-bpo": 8, "agent-tvcache": 4, "agent-patr": 2}
BRANCH_DIR = GRAPHS / "branch"
BRANCH_GPT_DIR = GRAPHS / "branch-gpt"
BRANCH_WIDTHS = {"branch-bpo": 8, "branch-tvcache": 8, "branch-patr": 4}
BRANCH_CAPS = {f"{t}-{s}": 12 for t in AGENT_TASKS for s in BRANCH_WIDTHS}
AGENT_CAPS = {f"{t}-{s}": 12 for t in AGENT_TASKS for s in AGENT_WIDTHS}
LEGACY_CONTROLLED = ("sqlite", "c4", "hf")
CAPS = {
    "django-bpo": 4, "django-tvcache": 2.25, "django-patr": 4,
    "xarray-bpo": 30.5, "xarray-tvcache": 30.5, "xarray-patr": 30.5,
    "ruff-bpo": 30.5, "ruff-tvcache": 30.5, "ruff-patr-long": 30.5,
    **{f"{t}-{s}": 12 for t in LEGACY_CONTROLLED for s in ("bpo", "tvcache", "patr")},
}
COMPACT = {"IDAX_HANDOFF_COMPACT": "on"}


def recordable(task, strategy):
    if strategy in EXPLORE_STRATEGIES:
        return task in EXPLORE_TASKS
    if strategy == "bpo-release":
        return task == "c4"
    return task in LEGACY_CONTROLLED and strategy in ("bpo", "tvcache", "patr")


def graph_path(label):
    for session in (SMOKE, DELIVERY):
        if label == session.stem:
            return session
    if label in BRANCH_CAPS:
        return BRANCH_DIR / (label + ".json")
    if label in AGENT_CAPS:
        return AGENT_DIR / (label + ".json")
    if label in EXPLORE_CAPS:
        return EXPLORATION / (label + ".json")
    if label in CAPS:
        return GRAPHS / (label + ".json")
    raise ValueError("unknown frozen graph")
