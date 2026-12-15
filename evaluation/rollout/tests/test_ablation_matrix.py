"""Four-way plans and receipts can be checked without images or a privileged host."""
import pytest

from evaluation.rollout.backends import DROP, IDAX, STATIC, UPSTREAM, VARIANTS, ablation_policy, get_profile
from evaluation.rollout.comparison import ABLATION_PAIRS, paired_rows
from evaluation.rollout.dag_report import CHECKPOINT_PAUSE_NS
from evaluation.rollout.matrix import campaign_cases, validate_receipt
from evaluation.rollout.tests.test_dag_report import matrix


def plan(batch="zero", order=tuple(VARIANTS.values()), **overrides):
    meta = matrix()["context"]["campaign"]
    targets = {}
    for name in order:
        flavor = get_profile(name)["build_flavor"]
        target = dict(ablation_policy(name), batch=batch, scenario="hf-grpo", build_id=flavor,
                      storage={k: {"device": "8:1"} for k in ("runtime", "image_cache")}, require_prepared=True)
        if name == DROP:
            target.update(overrides)
        targets[name] = target
    return campaign_cases(meta, order, 2, targets=targets, host={"name": "host"}, wait="zero",
                          verify=True, expected_rollouts=4, checkpoint_pause_ns=CHECKPOINT_PAUSE_NS)


def record(case):
    name = case["backend"]
    profile = get_profile(name)
    native = name in (IDAX, STATIC)
    result = matrix(wait="zero")["attempts"][int(native)]["result"]
    env = dict(profile["env"], IDAX_IMAGE_GC="on") if native else {}
    result["effective"]["ksm"] = False
    result.update(case, source_split=case["source"], cache_enabled=False, run_id=case["case_id"],
                  backend_profile=profile, evidence=dict(services=dict(server=dict(env=env))),
                  guest_kernel_sha256=case["build_id"], pre_run_backing_resident_bytes=0,
                  prepared_cache_key=name if native else UPSTREAM)
    return result


def test_sequence_reverses_and_identity_binds_all_settings():
    cases = plan()
    assert [c["variant"] for c in cases] == list(VARIANTS) + list(reversed(VARIANTS))
    assert [c["sequence"] for c in cases] == list(range(1, 9))
    assert len({c["config_id"] for c in cases}) == 4
    assert len({c["case_id"] for c in cases + plan("next")}) == 16
    assert not any(c["cold"] for c in cases)
    for override in ({"require_prepared": False}, {"guest_cache_policy": "natural"},
                     {"drop_host_caches": True}, {"host_cache_policy": "natural"}, {"variant": "A"}):
        with pytest.raises(ValueError):
            plan(**override)


def test_receipt_policy_and_readbacks_guard_resume():
    for case in plan():
        row = record(case)
        validate_receipt(case, row)
        for key in ("variant", "host_cache_policy", "guest_cache_policy", "batch", "scenario", "sequence",
                    "prepared_cache_key", "pre_run_backing_resident_bytes"):
            with pytest.raises(ValueError):
                validate_receipt(case, dict(row, **{key: None}))
        row["evidence"]["services"]["server"]["env"]["IDAX_INCREMENTAL_SEAL"] = "wrong"
        with pytest.raises(ValueError):
            validate_receipt(case, row)


def test_pairs_require_a_complete_round_but_preserve_failed_task_rewards():
    rows = list(map(record, plan()))
    rows[0]["successful_rollouts"] += 1
    rows[0]["terminal"][0]["task_reward"] = 1
    next(e for e in rows[0]["events"] if e["kind"] == "VERIFY")["task_reward"] = 1
    metrics = [p for p in paired_rows(rows) if p.get("metric") == "elapsed_ns"]
    assert len(metrics) == 8
    assert {(p["reference"], p["target"]): p["scope"] for p in metrics} == ABLATION_PAIRS
    assert {p["round"] for p in paired_rows(rows[1:])} == {2}
    assert not paired_rows([*rows[:3], dict(rows[3], batch="other")])
    for change in ({"run_id": rows[1]["run_id"]}, {"variant": None}, {"build_id": "other"},
                   {"guest_cache_policy": "wrong"}, {"prepared_cache_key": rows[2]["prepared_cache_key"]},
                   {"pre_run_backing_resident_bytes": 4096}):
        bad = paired_rows([*rows[:3], dict(rows[3], **change)])
        assert {p["status"] for p in bad} == {"EXCLUDED"}
