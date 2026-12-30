"""Exercise the A collector and its evidence chain with only an in-memory backend."""
import asyncio
from contextlib import nullcontext
import json
import sys
from types import SimpleNamespace

import pytest

from evaluation.workloads.common.sampling import flash
from evaluation.workloads.tasks.maven import deep, maven_prefix
from evaluation.workloads.runner import engine
from evaluation.workloads.runner.events import identity
from evaluation.workloads.common.graphs.trie import expand, fold
from evaluation.workloads.common.sampling import collect
from evaluation.workloads.tasks.maven import prefix_check as pc


def attempt(i):
    modules = ("log4j-api-java9,log4j-api,log4j-core-java9,log4j-core" if i in (0, 1, 4)
               else "log4j-api,log4j-core")
    return f"mvn -o -pl {modules} -am package"


def feedback(command):
    stdout = {"artifact": "b"*64 + "\n",
              "verify": '{"score":1,"checks":{"test":true},"passed":true}\n'}.get(command, "")
    return dict(exit_code=int(command.lstrip("\n").startswith("mvn -o -pl ")), signal=None, timed_out=False, shell_state_id="a"*64,
                stdout_truncated=False, stderr_truncated=False, stdout=stdout, stderr="", subshell=False)


def source():
    prepare = ("tar -xf /opt/offline-cache/java-11.0-zulu.tar -C /opt && "
               "tar -xf /opt/offline-cache/m2-repo.tar -C /root/.m2 && /opt/11.0-zulu/bin/java -version")
    paths = []
    for i in range(8):
        ops = []
        for role, command in (("inspect", "pwd"), ("prepare", prepare), ("attempt", attempt(i)),
                              ("ARTIFACT", "artifact"), ("VERIFY", "verify")):
            view = feedback(command)
            ops.append(dict(role=role, kind=role if role.isupper() else "TOOL", command=command, timeout=900,
                            stdin="", expected=identity(view), status=view["exit_code"]))
        paths.append(dict(id=f"t{i}", ops=ops))
    return dict(task="maven", strategy="rollout-tvcache", schedule=flash.MAVEN_SCHEDULE,
                input=dict(input_digest="maven", spec=dict(vcpu=1, memory_mib=4096, image={})),
                protocol=flash.PROTOCOL, shell_policy=flash.SHELL_POLICY, digests_only=True,
                limits=dict(flash.maven_settings(), feedback_policy=dict(capture_bytes=4096)),
                waves=fold(paths))


class Backend:
    session = SimpleNamespace(target=dict(memory_mib=4096), profile=dict(build_flavor="upstream"))

    def __init__(self):
        self.live, self.sandbox_ids, self.vm_evidence, self.capabilities = set(), {}, [], []

    async def create(self, work):
        assert work["env"]["RES_OPTIONS"] == "attempts:0"
        sid = len(self.vm_evidence)
        self.live.add(sid)
        assert len(self.live) <= 4
        self.sandbox_ids[sid] = str(sid)
        self.vm_evidence.append(dict(sandbox_id=str(sid), diskseq=sid+1, vcpu=1, memory_mib=4096,
                                     root_sources=[dict(role="upper", device=1, inode=sid+1)]))
        return sid

    def root_io(self, sid):
        return dict(diskseq=sid+1, read_sectors=0, write_sectors=0)

    async def exec(self, sid, step):
        assert sid in self.live and step["persistent"] and step["digest"]
        await asyncio.sleep(0)  # Make sibling dispatches interleave.
        return feedback(step["command"])

    async def delete(self, sid):
        self.live.remove(sid)


@pytest.fixture
def session(tmp_path, monkeypatch):
    async def guest(*args):
        return {}

    monkeypatch.setattr(engine, "sample_guest", guest)
    monkeypatch.setattr(maven_prefix, "validate", lambda graph: None)  # Synthetic frozen source only.
    check = SimpleNamespace(visit=lambda row, record: None, needs_exit_check=lambda row: False,
                            root=lambda row: None, memory_mib=4096)
    src = source()
    out = tmp_path / pc.LABEL / "check"
    out.mkdir(parents=True)
    e = engine.Engine(Backend(), out, maven_prefix.trace_header(src), run=pc.execute)
    e.checks, e.work, e.origin = check, src["input"], 0
    return e, src


def test_two_fresh_waves_and_exact_dispatch(session):
    e, src = session
    asyncio.run(pc.execute(e, src, maven_prefix.plan(src)))
    e.graph["digest"] = engine.graph_id(e.graph)
    assert not e.backend.live and engine.validate(e.graph) == 0
    assert [len(w["paths"]) for w in e.graph["waves"]] == [4, 4]
    paths = [p["ops"] for wave in e.graph["waves"] for p in wave["paths"]]
    assert len({ops[0]["command"] for ops in paths}) == 1
    assert {i for i, ops in enumerate(paths) if "log4j-api-java9" in ops[1]["command"]} == {0, 1, 4}
    for i, ops in enumerate(paths):
        assert all(op["feedback"]["exit_code"] == 0 for op in ops[:3])
        assert ops[4]["command"] == attempt(i) and ops[4]["feedback"]["exit_code"] == 1
    result = dict(events=e.rows, elapsed_ns=e.now(), evidence=dict(vms=e.backend.vm_evidence),
                  peak_snapshots=0, backend="agentenv-upstream")
    pc.physical_paths(e.out, e.graph, result)
    journal = e.out / "dispatch.jsonl"
    journal.write_bytes(journal.read_bytes().replace(b"artifact", b"changed", 1))
    with pytest.raises(ValueError, match="dispatch"):
        pc.physical_paths(e.out, e.graph, result)


def test_deep_projection_preserves_failures_bash_lines_and_verdict(session, monkeypatch):
    e, src = session
    paths = expand(src["waves"])
    donor = paths[4]["ops"]
    donor[:1] = donor[:1] * 5
    donor.insert(6, dict(donor[0], command="inspect pom"))
    donor[-2:-2] = [dict(donor[0], command=f"inspect {i}" + ("\nextra" if i == 31 else ""))
                    for i in range(7, 33)]
    src["waves"] = fold(paths)
    src["digest"] = engine.graph_id(src)
    with pytest.raises(ValueError, match="specific"):
        deep.plan(src)
    monkeypatch.setattr(deep, "BASE", src["digest"])
    commands = deep.plan(src)
    for name, steps in commands.items():
        assert steps[-2:] == ["artifact", "verify"]
        assert steps[deep.steps(name).index(6)].strip() == attempt(4)
        for pos, original in enumerate(deep.steps(name), 1):
            assert sum(c.count("\n") + 2 for c in steps[:pos]) == sum(
                c.count("\n") + 2 for c in commands["t4"][:original])
    e.graph = maven_prefix.trace_header(src, profile=deep.PROFILE)
    asyncio.run(pc.execute(e, src, commands))
    e.graph["digest"] = engine.graph_id(e.graph)
    maven_prefix.audit_trace(e.graph)
    graph = maven_prefix.build(src, e.graph, "b" * 64)
    maven_prefix.audit(graph)
    assert maven_prefix.original(graph) == src
    assert sorted(r["depth"] for r in maven_prefix.branch_depths(graph["waves"])) == [4, 19, 20, 28, 29, 29, 30]
    graph["waves"][-1]["paths"][0]["ops"][0]["command"] = "changed"
    with pytest.raises(ValueError):
        maven_prefix.audit(graph)


def test_divergence_stops_before_second_wave_and_identifies_exact_event(session):
    e, src = session
    commands = maven_prefix.plan(src)
    commands["t1"][4] = "unexpected"
    with pytest.raises(ExceptionGroup):
        asyncio.run(pc.execute(e, src, commands))
    first = pc.read(e.out / "first-divergence.json")
    event, = [row for row in e.rows if row["event_id"] == first["event"]]
    assert first["name"] == event["branch_id"] == "t1" and first["index"] == event["index"] == 4
    assert "unexpected" not in json.dumps(first) and "status" in first["reason"]
    assert len(e.backend.vm_evidence) == 4


def test_verified_export_binds_the_release_to_this_case(session, monkeypatch):
    from evaluation.workloads.tasks.maven import prefix_export

    e, src = session
    asyncio.run(pc.execute(e, src, maven_prefix.plan(src)))
    e.graph["digest"] = engine.graph_id(e.graph)
    cleanup = dict(verified=True, credentials_removed=True, forced_stop=False, processes=[], errors=[],
                   mounts=[], ublk=[], unexpected_vms=[], source_fds=[], unreleased_sandbox_handles=[],
                   unreleased_snapshot_count=0)
    result = dict(events=e.rows, elapsed_ns=e.now(), evidence=dict(vms=e.backend.vm_evidence), peak_snapshots=0,
                  backend="agentenv-upstream", variant="A", build_id=pc.rollout.BUILDS["A"], status="PASS",
                  service_cleanup=cleanup, wait="zero", graph_id=e.graph["digest"], input_digest="maven",
                  image={}, fair=True, effective=dict(allow_internet_access=False), rollout_started=True,
                  guest_cache_policy="natural", prepared_cache_verified=True, require_prepared=True,
                  image_cache_reused=True, prepared_cache_root="fixture")
    for name, data in (("trajectory", e.graph), ("result", result), ("request", dict(workload=src["input"]))):
        (e.out / (name + ".json")).write_bytes(pc.canonical(data) + b"\n")
    monkeypatch.setattr(pc, "original", lambda base: src)
    monkeypatch.setattr(pc, "require_offline", lambda: None)
    monkeypatch.setattr(pc, "load_asb_runtime", lambda: None)
    monkeypatch.setitem(sys.modules, "zero_residency", SimpleNamespace(audit_zero_residency=lambda *_: None))
    monkeypatch.setattr(prefix_export, "export", lambda base, trace, digest: (trace, digest))
    path = e.out.parent / "upstream/released/prefix-check.json"
    path.parent.mkdir(parents=True)
    release = dict(prepared=dict(cleanup=cleanup, root="fixture"), results={pc.LABEL: identity(result)})
    path.write_bytes(pc.canonical(release))
    assert pc.export(e.out.parents[1]) == (e.graph, identity(result))
    release["results"][pc.LABEL] = "different"
    path.write_bytes(pc.canonical(release))
    with pytest.raises(ValueError, match="release"):
        pc.export(e.out.parents[1])


def test_no_credentials_or_repeated_execution(tmp_path, monkeypatch):
    for name in pc.API_KEYS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("EPCC_API_KEY", "fixture")
    with pytest.raises(ValueError, match="credentials"):
        pc.main(tmp_path, "run")
    monkeypatch.delenv("EPCC_API_KEY")
    monkeypatch.setattr(pc, "original", lambda base: source())
    monkeypatch.setattr(pc, "sampling_lease", nullcontext)
    root = tmp_path / "prefix-check"
    (root / "check").mkdir(parents=True)
    (root / "upstream").mkdir()
    (root / "upstream/target.json").write_text("{}")
    with pytest.raises(ValueError, match="fresh"):
        pc.main(tmp_path, "run")


def test_export_uses_the_offline_namespace(tmp_path, monkeypatch):
    for name in pc.API_KEYS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(collect, "STATE", tmp_path / "state")
    argv = []
    monkeypatch.setattr(collect.os, "execv", lambda binary, args: argv.extend(args))
    pc.main(tmp_path, "export")
    assert "--clearenv" in argv and "--unshare-net" in argv
    assert argv[-3:] == [pc.__name__, tmp_path, "offline-prefix-export"]
