"""Offline checks for typed source search and retained patch evidence."""
from hashlib import sha256
from itertools import product
import json
import shlex

import pytest

from evaluation.workloads.tasks import agent_code as code


def script(command):
    executable, flag, option, body = shlex.split(command)
    assert executable in ("python", "/opt/miniconda3/envs/testbed/bin/python")
    assert (flag, option) == ("-B", "-c")
    return compile(body, "<guest>", "exec")


@pytest.mark.parametrize("task", ["django", "xarray"])
def test_all_typed_commands_compile(task):
    for stage, kind in product(range(4), ("publish", "solve")):
        fields = code._options(task, stage, kind)
        prompt = code.schema(task, stage, kind)
        for values in product(*fields.values()):
            args = dict(zip(fields, values))
            assert all(v in prompt for v in values)
            script(code.command(task, stage, kind, args))
            if kind == "solve":
                script(code.score(task, stage, args))
                script(code.verify(task, stage, args))
    script(code.artifact(task))


@pytest.mark.parametrize("kind,args", [
    ("solve", {"model": "fold", "index": "exact", "shell": "pwd"}),
    ("solve", {"model": "ignore", "index": "ignore; pwd"}),
    ("solve", {"model": "exact"}),
    ("publish", {"focus": "optimizer"}),  # Valid only in the next stage.
    ("publish", {"focus": ["addition"]}),
    ("unknown", {}),
])
def test_reject_invalid_calls(kind, args):
    with pytest.raises(ValueError):
        code.command("django", 0, kind, args)


def test_django_candidate_preserves_fallback_and_model_case_rule():
    fixture = """
class IndexOperation:
    def reduce(self, operation, app_label):
        return False


class AddIndex(IndexOperation):
    model_name = 'Pony'
    index = type('Index', (), {'name': 'pony_idx'})


class RemoveIndex(IndexOperation):
    model_name = 'pony'
    name = 'pony_idx'
"""
    for mode, expected in [("exact", False), ("fold", [])]:
        env = dict(original=fixture)
        exec(code._django_patch(dict(model=mode, index="exact")), env)
        exec(env["proposed"], env)
        add, remove = env["AddIndex"](), env["RemoveIndex"]()
        assert add.reduce(remove, "app") == expected
        remove.name = "other"
        assert add.reduce(remove, "app") is False
        assert add.reduce(object(), "app") is False


def test_xarray_candidate_only_changes_reset_and_preserves_payload():
    fixture = """
class Dataset:
    _coord_names = {'x', 'aux'}
    def reset_index(self, variables, new_variables, drop_variables):
        coord_names = set(new_variables) | self._coord_names
        return coord_names
    def reorder_levels(self):
        pass
"""
    for mode, expected in [("none", {"x", "aux", "a"}), ("remaining", {"aux", "a"})]:
        env = dict(original=fixture)
        exec(code._xarray_patch(dict(include="both", filter=mode)), env)
        exec(env["proposed"], env)
        assert env["Dataset"]().reset_index({"a", "aux", "payload"}, {"a"}, ["x"]) == expected


def test_rank_and_artifact_are_bound_to_the_actual_source(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    source = tmp_path / code._DJ
    source.parent.mkdir(parents=True)
    source.write_bytes(b"candidate")
    digest = sha256(source.read_bytes()).hexdigest()
    report = dict(stage=0, source=digest, passed=dict(cancel=True, other_index=False))
    (tmp_path / ".agent-regression.json").write_text(json.dumps(report))
    score = script(code.score("django", 0, dict(model="fold", index="ignore")))
    exec(score, {})
    exec(script(code.artifact("django")), {})
    assert capsys.readouterr().out == f"1\n{digest}\n"
    source.write_bytes(b"changed")
    with pytest.raises(AssertionError):
        exec(score, {})
