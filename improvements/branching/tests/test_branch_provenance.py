"""The paid endpoint check is accounted once, outside the frozen C4 path."""
import pytest

from evaluation.workloads import agent_provider as epcc, branching
from evaluation.workloads.runner.events import identity
from improvements.branching.scripts.provenance import gpt_probe_reserve


def test_gpt_probe_recreates_original_model_tier_and_reservation():
    fields = dict(api="responses", model="gpt-6.1-sol", request_id="probe",
                  price_id=identity(epcc.PRICING["gpt-6.1-sol"]),
                  prompt_sha256=identity(branching.message("c4", branching.Step(0), [], narrow=True)))
    rows = [dict(event="initial"),
            dict(event="reserve", usd=.00129265, tokens=3041, **fields),
            dict(event="receipt", **fields)]
    assert gpt_probe_reserve(rows) == .00129265
    for field, value in (("model", epcc.FALLBACK), ("price_id", identity(epcc.PRICING)),
                         ("prompt_sha256", identity("changed")), ("tokens", 3040), ("usd", .001)):
        with pytest.raises(ValueError, match="wrong GPT probe"):
            gpt_probe_reserve([rows[0], {**rows[1], field: value}, rows[2]])
