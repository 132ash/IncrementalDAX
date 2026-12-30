"""Controlled Maven TVCache preparation, separate from the original model trace."""
from copy import deepcopy
import re

from evaluation.workloads.inputs import rollout_workload
from evaluation.workloads.tasks.maven import deep
from evaluation.workloads.common.sampling.flash import MAVEN_SCHEDULE
from evaluation.workloads.runner.engine import graph_id, validate
from evaluation.workloads.runner.events import check, identity
from evaluation.workloads.common.replay.replay import compare_operation
from evaluation.workloads.common.graphs.trie import expand, fold

PROFILE = "maven-module-tree-v5"
SHARED_STEPS = 3
_NAMES = tuple(f"t{i}" for i in range(8))
_REPO = "tar -xf /opt/offline-cache/m2-repo.tar -C /root/.m2"
_JDK = re.compile(r"tar -xf /opt/offline-cache/java-(\d+(?:\.\d+)+-zulu)\.tar -C "
                  r"(/opt(?:/[A-Za-z0-9_-]+)*)( --strip-components=1)?(?=\s|;|$)")
_PROJECTS = ("log4j-api,log4j-core", "log4j-api-java9,log4j-api,log4j-core-java9,log4j-core")


def _projects(ops):
    """Reconstruct the POM inspection from the first real reactor selection."""
    attempt = next((o["command"] for o in ops if o.get("role") == "attempt"), "")
    selected = re.findall(r"(?:^|\s)-pl\s+(\S+)", attempt.replace("\\\n", " "))
    check(len(selected) == 1 and selected[0] in _PROJECTS, "unrecognized first Maven reactor")
    return " && ".join("test -s " + name + "/pom.xml" for name in selected[0].split(","))


def _split(ops):
    """Lift only two recognized extracts out of the initial preparation.

    Keep the setup shell's original guards, exports, status handling and version
    checks. All later operations, including failed attempts, stay in order.
    """
    cut = next((i for i, op in enumerate(ops) if op.get("role") != "inspect"), None)
    check(cut and ops[cut].get("role") == "prepare" and ops[cut]["kind"] == "TOOL"
          and len(ops) > cut + 3, "missing independent Maven setup and suffix")
    setup = ops[cut]["command"]
    matches = list(_JDK.finditer(setup))
    check(len(matches) == 1 and setup.count(_REPO) == 1 and setup.count("tar -xf ") == 2
          and re.search(re.escape(_REPO) + r"(?=\s|;|$)", setup), "unrecognized Maven extracts")
    jdk, = matches
    version, root, strip = jdk.groups()
    java = root + ("" if strip else "/" + version) + "/bin/java"
    version_check = (java + " -version" in setup or
                     "export JAVA_HOME=" + java.removesuffix("/bin/java") + " &&" in setup
                     and '"$JAVA_HOME/bin/java" -version' in setup)
    check(jdk.end() < setup.index(_REPO) and version_check,
          "inconsistent JDK target")
    repo_ok = "test -d /root/.m2/repository"
    java_ok = "test -x " + java
    # Persistent Bash reports absolute input lines. guest_shell sends one
    # eval and one status line per command in addition to its embedded LFs.
    # Preserve removed source lines in the edited setup, never add a TOOL,
    # touch a suffix command or ignore a line number in a diagnostic.
    removed = sum(o["command"].count("\n") + 2 for o in ops[:cut])
    setup = setup.replace(jdk[0], java_ok).replace(_REPO, repo_ok)
    # Status can refresh the Git index. Keep the original operation when
    # replacing its enclosing inspection. Other paths still run it later.
    status = re.compile(r"(?:^|[;|&\n])\s*git status --short(?=\s*(?:[;|&\n]|$))")
    if any(status.search(o["command"]) for o in ops[:cut]):
        setup = "git status --short && " + setup
    setup = "\n" * max(0, removed - 2 * SHARED_STEPS) + setup
    commands = ["mkdir -p /root/.m2 && " + _REPO + " && " + repo_ok,
                _projects(ops[cut + 1:]),
                "mkdir -p " + root + " && " + jdk[0] + " && " + java_ok,
                setup]
    return cut, commands + [o["command"] for o in ops[cut + 1:]]


def _routes(source):
    check(source["task"] == "maven" and source["strategy"] == "rollout-tvcache"
          and source.get("schedule") == MAVEN_SCHEDULE and source.get("digests_only")
          and "control" not in source and "record_type" not in source, "wrong TVCache source")
    paths = expand(source["waves"])
    check(tuple(p["id"] for p in paths) == _NAMES, "incomplete TVCache paths")
    return {p["id"]: p["ops"] for p in paths}


def plan(source, profile=PROFILE):
    if profile == deep.PROFILE:
        return deep.plan(source)
    check(profile == PROFILE, "unknown Maven tree")
    return {name: _split(ops)[1] for name, ops in _routes(source).items()}


_DUMP = re.compile(
    r"(?m)^--- run stdout ---\n(?P<time>\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{9}Z)"
    r"(?P<body> main ERROR [^\n]+\n)--- run stderr ---\n--- stdout bytes ---\n"
    r"(?P<dump>(?:(?: [a-f0-9]{2}){1,16}\n)+)\Z"
)
_MINUTE = r"\d{4}-\d\d-\d\d \d\d:\d\d"
_JAR = re.compile(r"(?m)^( +\d+  )(" + _MINUTE + r")(?=   (?:META-INF|org/apache/logging)/[^\n]+\n)")
_NEW_JARS = "\nJAR_RELEVANT_ENTRIES\n"
JAR_RULE = "stdout/jar-entry-minute"


def _hex(data):
    raw = data.encode()
    return "".join(" " + raw[i:i+16].hex(" ") + "\n" for i in range(0, len(raw), 16))


def verify_clock(view, proof):
    """Reconstruct the exact sampled digest, only substituting the proven clock slots."""
    check(not view["stdout_truncated"] and "stdout_sha256" not in view, "incomplete clock evidence")
    original = proof["timestamp"]
    if isinstance(original, list):
        head, label, tail = view["stdout"].partition(_NEW_JARS)
        check(label and head.startswith("JAR_API_EXIT=0 JAR_CORE_EXIT=0\n")
              and len(_JAR.findall(tail)) == len(original) == len(tail.splitlines()), "different JAR entry count")
        dates = iter(original)
        restored = dict(view, stdout=head + label + _JAR.sub(lambda m: m[1] + next(dates), tail))
        check(identity(restored) == proof["original"], "different JAR contents or listing")
        return restored
    m = _DUMP.search(view["stdout"])
    check(m and m["dump"] == _hex(m["time"] + m["body"]), "different text and hex dump")
    text = (view["stdout"][:m.start("time")] + original + view["stdout"][m.end("time"):m.start("dump")]
            + _hex(original + m["body"]))
    restored = dict(view, stdout=text)
    check(identity(restored) == proof["original"], "different original byte dump")
    return restored


def source_clocks(raw):
    clocks = {}
    for wave in raw["waves"]:
        for path in wave["paths"]:
            for op in path["ops"]:
                if op["kind"] != "TOOL":
                    continue
                m = _DUMP.search(op["feedback"]["stdout"])
                if m and "od -An -t x1" in op["command"]:
                    stamp = m["time"]
                elif "unzip -l" in op["command"] and _NEW_JARS in op["feedback"]["stdout"]:
                    stamp = [x[1] for x in _JAR.findall(op["feedback"]["stdout"].partition(_NEW_JARS)[2])]
                else:
                    continue
                if stamp:
                    clocks[op["expected"]] = stamp
                    verify_clock(op["feedback"], dict(original=op["expected"], timestamp=stamp))
    return clocks


def _with_proof(op, clocks):
    if op["expected"] not in clocks:
        return op
    stamp = clocks[op["expected"]]
    check(op["kind"] == "TOOL", "unexpected clock proof")
    if isinstance(stamp, list):
        check("replay_rules" not in op and "unzip -l" in op["command"] and "JAR_RELEVANT_ENTRIES" in op["command"] and stamp
              and all(re.fullmatch(_MINUTE, d) for d in stamp), "invalid JAR proof")
    else:
        check(op.get("replay_rules") == ["stdout/log4j-time"] and "od -An -t x1" in op["command"]
              and re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{9}Z", stamp), "invalid log proof")
    return dict(op, clock_proof=dict(original=op["expected"], timestamp=stamp))


def trace_header(source, clocks=None, profile=PROFILE):
    return dict(schema=1, task="maven", strategy="rollout-tvcache", capacity=4,
                record_type="prefix-check", origin=profile, reference=source, waves=[],
                plan_digest=identity(plan(source, profile)), source_clocks=clocks or {},
                input=rollout_workload("maven") if profile == deep.PROFILE else source["input"],
                **{k: source[k] for k in ("protocol", "shell_policy", "schedule", "limits")})


def _success(state):
    check(re.fullmatch("[0-9a-f]{64}", state), "unverified shell state")
    return dict(exit_code=0, signal=None, timed_out=False, stdout="", stderr="", stdout_truncated=False,
                stderr_truncated=False, subshell=False, shell_state_id=state)


def _check(source, ops, cut, index, observed, clocks=None):
    if index < SHARED_STEPS:
        check(observed == _success(observed["shell_state_id"]), "failed shared preparation")
    else:
        op = _with_proof(ops[cut + index - SHARED_STEPS], clocks or {})
        if "clock_proof" in op:
            observed = verify_clock(observed, op.pop("clock_proof"))
        _, _, reason = compare_operation(source, op, observed)
        check(reason is None, f"controlled suffix mismatch ({reason})")


def check_step(source, name, index, observed, clocks=None, profile=PROFILE):
    """Stop reconstruction immediately on the first changed outcome."""
    if profile == deep.PROFILE:
        index = deep.steps(name)[index] - 1
        name = deep.DONOR
    ops = _routes(source)[name]
    cut, commands = _split(ops)
    check(0 <= index < len(commands), "unexpected controlled step")
    _check(source, ops, cut, index, observed, clocks)


def audit_trace(trace):
    source = trace["reference"]
    routes = _routes(source)
    validate(source)
    profile = trace["origin"]
    check(profile != deep.PROFILE or not trace["source_clocks"], "unexpected deep replay clocks")
    check(dict(trace, waves=[], digest=None) == dict(trace_header(source, trace["source_clocks"], profile), digest=None)
          and len(trace["waves"]) == 2, "changed controlled input or wave count")
    states = set()
    for n, wave in enumerate(trace["waves"]):
        check(wave == dict(paths=wave["paths"], release=[])
              and tuple(p["id"] for p in wave["paths"]) == _NAMES[n*4:n*4+4], "not eight separate roots")
        for path in wave["paths"]:
            name = path["id"]
            check(path == dict(id=name, parent=None, save=None, ops=path["ops"]), "unexpected prefix checkpoint")
            route = routes[deep.DONOR if profile == deep.PROFILE else name]
            cut, commands = _split(route)
            positions = ([i - 1 for i in deep.steps(name)] if profile == deep.PROFILE else range(len(commands)))
            if profile == deep.PROFILE:
                commands = deep.project(commands, name)
            check(len(path["ops"]) == len(positions), "incomplete controlled path")
            for i, op, command in zip(positions, path["ops"], commands, strict=True):
                view = op["feedback"]
                kind = "TOOL" if i < SHARED_STEPS else route[cut + i - SHARED_STEPS]["kind"]
                check(op == dict(kind=kind, command=command, timeout=900, stdin="", feedback=view,
                                 expected=identity(view)), "changed controlled command or feedback")
                _check(source, route, cut, i, view, trace["source_clocks"])
                if i < SHARED_STEPS:
                    states.add(view["shell_state_id"])
    check(len(states) == 1, "different shell states at controlled cuts")


def branch_depths(waves):
    """Cumulative tool depth, reader count and physical fanout of every fork."""
    depths = {None: 0}
    rows = []
    for i, wave in enumerate(waves):
        for p in wave["paths"]:
            depths[p["id"]] = depths[p["parent"]] + sum(o["kind"] == "TOOL" for o in p["ops"])
            if p["save"]:
                children = sum(q["parent"] == p["id"] for q in waves[i+1]["paths"])
                rows.append(dict(node=p["id"], depth=depths[p["id"]], paths=len(p["traces"]), children=children))
    return rows


def _compiled(source, state, observed, clocks):
    """Use the new raw hashes for exact folding. Retain every suffix comparison."""
    paths, dropped = [], {}
    for name, route in _routes(source).items():
        cut, commands = _split(route)
        dropped[name] = cut
        ops = [dict(kind="TOOL", role=role, stdin="", timeout=900, command=c,
                    status=0, expected=identity(_success(state))) for c, role in
               zip(commands[:SHARED_STEPS], ("prepare", "inspect", "prepare"), strict=True)]
        for i, old in enumerate(route[cut:], SHARED_STEPS):
            op = dict(_with_proof(old, clocks), command=commands[i])
            if "clock_proof" in op and "replay_expected" not in old:
                op.update(replay_expected=old["expected"], replay_rules=[JAR_RULE])
            if "replay_expected" in op:
                op["expected"] = observed[name][i]["expected"]
            ops.append(op)
        paths.append(dict(id=name, ops=ops))
    waves = fold(paths)
    check({o["clock_proof"]["original"] for p in paths for o in p["ops"] if "clock_proof" in o}
          == set(clocks), "unbound dump clock")
    check(expand(waves) == paths and len(waves[0]["paths"]) == 1
          and len({r["depth"] for r in branch_depths(waves) if r["children"] >= 2}) >= 3,
          "missing multiple depths of verified shared setup")
    return waves, dropped


def build(source, trace, result_digest):
    validate(trace)
    check(trace["reference"] == source and re.fullmatch("[0-9a-f]{64}", result_digest),
          "different source or missing verification receipt")
    actual = {p["id"]: p["ops"] for w in trace["waves"] for p in w["paths"]}
    state = actual["t0"][0]["feedback"]["shell_state_id"]
    profile = trace["origin"]
    if profile == deep.PROFILE:
        waves, dropped = deep.compile_paths(source, state, actual)
    else:
        waves, dropped = _compiled(source, state, actual, trace["source_clocks"])
    control = dict(profile=profile, original_waves=source["waves"], base_digest=source["digest"],
                   trace_digest=trace["digest"], result_digest=result_digest, shell_state_id=state,
                   replaced_inspections=dropped, plan_digest=trace["plan_digest"], source_clocks=trace["source_clocks"])
    graph = deepcopy(dict(source, waves=waves, control=control))
    graph["digest"] = graph_id(graph)
    validate(graph)
    return graph


def original(graph):
    control = graph["control"]
    base = {k: v for k, v in graph.items() if k != "control"}
    base.update(waves=control["original_waves"], digest=control["base_digest"])
    check("record_type" not in base and base.get("digests_only") is True, "wrong controlled source")
    validate(base)
    return base


def audit(graph):
    source = original(graph)
    control = graph["control"]
    check(control.keys() == {"profile", "original_waves", "base_digest", "trace_digest", "result_digest",
                             "shell_state_id", "replaced_inspections", "plan_digest", "source_clocks"}
          and control["plan_digest"] == identity(plan(source, control["profile"]))
          and all(re.fullmatch("[0-9a-f]{64}", control[k]) for k in ("result_digest", "trace_digest")),
          "invalid prefix provenance")
    observed = {p["id"]: p["ops"] for p in expand(graph["waves"])}
    if control["profile"] == deep.PROFILE:
        check(not control["source_clocks"], "unexpected deep replay clocks")
        waves, dropped = deep.compile_paths(source, control["shell_state_id"], observed)
    else:
        waves, dropped = _compiled(source, control["shell_state_id"], observed, control["source_clocks"])
    check(graph["waves"] == waves and control["replaced_inspections"] == dropped,
          "different controlled TVCache projection")
