"""Explicitly reviewed BPO derivatives. No previous feedback enters a new model query."""
import json
from hashlib import sha256

from evaluation.workloads.runner.events import check, identity

# Original private partial.json, public natural ops, and edited (role, command, source feedback)
# sequence including the submission. The last digest also travels in the portable registration.
PINS = {
    "xarrayclean": (
        "1af5480cf50690255e380b29f685484389f9fa2eee034414d48d123242af4cab",
        "31b1926431af871b5dbda9a0707cd10f058ecdb75406cac5d0e1de876319f43f",
        "fa1620a8995fe56896e17a8ec7fe6fb98cdb011135442b42c4569a1214bc3963"),
    "maven": (
        "28687f540555a44fffcb1eb3b6bacb8c8b0b0b4496902cb99831518e07a2639f",
        "db45d774b0183b1dbed03a2e6a02ef5322cd8a839a43b62834a56e0d6a80dbed",
        "16bff1a0bf9512a81bd91f20a3098c5baf85f22286fe0243c71ed2f7894214b1"),
    "pdf": (
        "09c5819d7302c84d4cb68585593d17c1253c930ec5732140d0c07f76b9e78b0b",
        "616d331049555b0a514bfa7bc886eaff1e8993e3c123358f794d51316838feb6",
        "969be6b851ffb2855ff6a7748a18ff3b07dc5ecb314f727980f8ea98af9ff98a"),
    "fasttext": (
        "4f04dccc5f5320d223e1a9b12faee931ebaf7325944472b350d3954ebade57fc",
        "9e26a1bf050bf791a08ca9275aa17bbbea83edcc3149bb287987df05735a145a",
        "66d5c178d7658b272b56cba124bea7ce23134b6c290c376cfb2fccc716062494"),
    "cython": (
        "67cb73807c344d08f80f27a3f1083d5792d8d90da715baef6dc157434ae20f5a",
        "d338ecd3e6f26524e8281b553b697f80d10953e0493f53d02bb8077b9183039b",
        "28c34f99646e66a4f55e4e972ea23283616b94b8c28d52750400d0fbf1a1dbba"),
}
# Tg7OBpMn closed after 41 acknowledged tools. Only the contiguous path
# through the first size-eligible full model is a donor for final selection.
FIT_SCOPE = "fasttext-fit-bpo"
FIT_PINS = (
    "9ebbf16b90809ded40e45840ba4e51a7b7b974706046d3443d13a6c49d94512f",
    "2737d40a127515501e28f286477d3caa90ff36804644729c5adb4670fd68e751",
    "dd2242de9378e99a5904335a5264e443a309e4a7164ef9573f337a6359ea3509",
)
PARTIAL = {"fasttext-derived-bpo": 16, FIT_SCOPE: 21}
PYTEST_SCOPE = "xarrayclean-pytest-bpo"
CLI_SCOPE = "pdf-cli-bpo"
SCOPES = {task + "-derived-bpo": task for task in PINS}
SCOPES.update({PYTEST_SCOPE: "xarrayclean", CLI_SCOPE: "pdf", FIT_SCOPE: "fasttext"})
REPLACED = {"xarrayclean-derived-bpo": PYTEST_SCOPE, "pdf-derived-bpo": CLI_SCOPE}


def pins(scope):
    if scope == FIT_SCOPE:
        return FIT_PINS
    receipt, seed, actions = PINS[SCOPES[scope]]
    if scope == CLI_SCOPE:
        actions = "7c635b7ddd24f634c64bdceb8f58fdf14fb862f5771176b834a6b88330900b4d"
    return receipt, seed, actions


def edit(scope, index, command):
    task = SCOPES[scope]
    if task == "xarrayclean":
        return command
    if task == "maven":
        from evaluation.workloads.tasks.maven.stabilize import edit as transform
    elif scope == CLI_SCOPE:
        from evaluation.workloads.tasks.pdf.stabilize import cli_edit as transform
    elif task == "pdf":
        from evaluation.workloads.tasks.pdf.stabilize import edit as transform
    elif scope == FIT_SCOPE:
        from evaluation.workloads.tasks.fasttext.stabilize import fit_edit as transform
    elif task == "fasttext":
        from evaluation.workloads.tasks.fasttext.stabilize import edit as transform
    elif task == "cython":
        from evaluation.workloads.tasks.cython.stabilize import edit as transform
    else:
        raise ValueError("unreviewed source")
    return transform(index, command)


def actions(scope, ops):
    return [(op.get("role", "submit"), edit(scope, i, op["command"]) if op["kind"] == "TOOL" else None,
             op["expected"]) for i, op in enumerate(ops if scope in PARTIAL else ops[:-1], 1)]


def load(base, graph):
    from .design import natural
    from evaluation.workloads.inputs import rollout_workload

    task = graph["task"]
    scope = graph["scope"]
    check(SCOPES.get(scope) == task, "wrong derived task")
    pinned, seed, edited = pins(scope)
    path = base / "source.json"
    check(path.resolve(strict=True) == path
          and graph["limits"]["source_receipt"] == pinned
          and graph["limits"]["seed"] == seed and graph["limits"]["actions"] == edited, "wrong source policy")
    data = path.read_bytes()
    check(sha256(data).hexdigest() == pinned, "wrong source receipt")
    receipt = json.loads(data)
    original = receipt["graph"]
    check(original["input"] == rollout_workload(task) and original["task"] == task
          and original["strategy"] == "rollout-bpo", "different source input")
    if scope in PARTIAL:
        from .shared import canonical_ops
        path, = receipt["unfinished_wave"]["paths"]
        ops = canonical_ops(original, path)
        check(path["id"] == "natural" and path["parent"] is None and not original["waves"]
              and len(ops) == len(original["turns"]["natural"])
              and len(ops) == (41 if scope == FIT_SCOPE else PARTIAL[scope])
              and all(o["kind"] == "TOOL" for o in ops), "incomplete source prefix")
        if scope == FIT_SCOPE:
            check(original["scope"] == "fasttext-derived-bpo", "different fastText source")
            ops = ops[:PARTIAL[scope]]
    else:
        ops = natural(original)["ops"]
    check(identity(ops) == seed and identity(actions(scope, ops)) == edited, "different source or manual edits")
    return dict(id="seed", ops=ops)


def check_natural(graph, ops):
    """Validate the edited decisions and original anchors even after removing private receipts."""
    turns = graph["turns"]["natural"]
    check(len(turns) == len(ops) - 1 and [o["kind"] for o in ops[-2:]] == ["ARTIFACT", "VERIFY"],
          "incomplete derived trunk")
    series = []
    depth = PARTIAL.get(graph["scope"], len(turns))
    check(depth <= len(turns) and all("inference" in t and "reuse" not in t for t in turns[depth:]),
          "missing new decisions after partial source")
    for i, turn in enumerate(turns[:depth]):
        ref = turn.get("reuse", {})
        check(ref.get("source") == "seed" and ref.get("index") == i, "wrong source coordinate")
        series.append((turn["role"], ops[i]["command"] if i < len(turns)-1 else None, ref["expected"]))
    check(identity(series) == pins(graph["scope"])[2], "changed derived actions")
