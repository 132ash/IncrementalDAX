"""Check actual guest shell boundaries locally, including snapshot-local metadata."""
from copy import deepcopy
import http.client
import json
from pathlib import Path
import threading

import pytest

from evaluation.workloads.common.sampling.shared_frontier import pause, winner
from evaluation.workloads.runner.vm.guest_shell import Control, ControlServer, PersistentBash
from evaluation.workloads.tasks.c4 import frontier


PACK = "python3 /app/compress.py /app/c4_sample /app/shards"


@pytest.fixture
def root(tmp_path):
    (tmp_path / "c4_sample").mkdir()
    (tmp_path / "compress.py").write_text(
        "from pathlib import Path\nimport sys\nout = Path(sys.argv[2])\n"
        "out.mkdir()\n(out / 'part').write_bytes(b'chunk')\n")
    return tmp_path


def test_single_rpc_p0_then_p1_then_restore_and_private_to_frozen(root):
    with ControlServer(("127.0.0.1", 0), Control) as server:
        server.token = "fixture"
        server.shell = PersistentBash(root, dict(PATH="/usr/bin:/bin"))
        server.shards = frontier.ShardProbe(root)
        thread = threading.Thread(target=server.serve_forever, args=(0.01,))
        thread.start()
        try:
            def tool(command):
                conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
                payload = dict(command=command, timeout=3, c4_frontier=True)
                try:
                    conn.request("POST", "/bash", json.dumps(payload), {"X-ASB-Token": server.token})
                    reply = json.loads(conn.getresponse().read())
                finally:
                    conn.close()
                assert reply["exit_code"] == 0
                return dict(kind="TOOL", command=command, c4_frontier=reply["c4_frontier"], feedback=reply)

            p0 = tool("python3 compress.py c4_sample shards")
            observe = tool("ls shards")
            p1 = tool("echo 'pass' > decompress.py")
            restore = tool("python3 decompress.py shards")
        finally:
            server.shutdown()
            thread.join()
            server.shell.close()
    ops = [p0, observe, p1, restore]
    frontier.validate_path(ops)
    assert p0["c4_frontier"] == dict(frontier.empty_evidence(), pack="ok", shards=True,
                                     layout=dict(files=1, bytes=5, max_entries=1, max_bytes=5))
    assert [frontier.event_for(op) for op in ops] == ["P0", None, "P1", "restore"]
    assert not restore["c4_frontier"]["shards"]
    cuts = [dict(parent="trunk0", reason="P0")]
    assert pause("c4", "trunk0", [p0], []) == "P0"
    assert not pause("c4", "trunk1", [p0, observe], cuts)
    assert pause("c4", "trunk1", ops[:3], cuts) == "P1"
    assert not pause("c4", "trunk1", [p0, restore], cuts)
    frozen = [dict(kind="TOOL", command=o["command"], status=0, c4_frontier=o["c4_frontier"]) for o in ops]
    frontier.validate_path(frozen)
    for i, reason in enumerate(("P0", "P1", "restore")):
        segment = [frozen[j] for j in (0, 2, 3)]
        assert pause("c4", f"g{i}p0", segment[:i+1], []) == reason
    assert not pause("c4", "g2p0", [p0, restore, restore], [])
    paths = [dict(id="g1p0", ops=[p1]), dict(id="g1p1", ops=[restore])]
    assert winner("c4", paths, {}, [p0]) == dict(parent="g1p1", reason="restore")
    for invalid in (frozen[1:], [*frozen, frozen[2]], [*frozen, frozen[0]],
                    [dict(frozen[0], command=PACK + " && true")], [dict(frozen[0], status=1)]):
        with pytest.raises(ValueError, match="C4 frontier"):
            frontier.validate_path(invalid)
    tampered = deepcopy(frozen)
    tampered[0]["c4_frontier"]["layout"]["max_entries"] = 31
    with pytest.raises(ValueError, match="C4 frontier"):
        frontier.validate_path(tampered)


def test_replacement_invalidates_even_same_path_same_size_and_no_shard_reads(root, monkeypatch):
    probe = frontier.ShardProbe(root)
    probe.before(PACK, str(root))
    out = root / "shards"
    out.mkdir()
    (out / "file").write_bytes(b"first")
    (root / "replacement").write_bytes(b"other")
    result = dict(shell_state_id="x", exit_code=0)
    with monkeypatch.context() as patch:
        patch.setattr(Path, "open", lambda *a, **k: pytest.fail("unexpected file read"))
        assert probe.after(result)["shards"]
    child = deepcopy(probe)
    child.before("mv replacement shards/file && echo pass > decompress.py", str(root))
    (root / "replacement").replace(out / "file")
    (root / "decompress.py").write_text("pass")
    data = child.after(result)
    assert data["decoder"] and not data["shards"]
    assert not frontier.event_for(dict(c4_frontier=data, status=0))
    child.before("echo new > decompress.py", str(root))
    (root / "decompress.py").write_text("revision")
    assert not child.after(result)["shards"]


def test_sample_debugging_requires_a_prior_successful_small_pack(root):
    (root / "decompress.py").write_text("pass")
    (root / "other").mkdir()
    probe = frontier.ShardProbe(root)
    ops = []

    def run(command, code, create=None):
        probe.before(command, str(root))
        if create:
            (root / create).mkdir()
            (root / create / "part").write_bytes(b"x")
        data = probe.after(dict(exit_code=code, shell_state_id="x"))
        ops.append(dict(kind="TOOL", command=command, status=code, c4_frontier=data))
        return frontier.event_for(ops[-1])

    assert run(PACK, 0, "shards") == "P0"
    assert not run("python3 decompress.py /app/other", 1)
    assert not run("python3 compress.py /app/other /app/small", 0, "small")
    assert run("python3 decompress.py /app/small", 1) == "P1"
    frontier.validate_path(ops)
    with pytest.raises(ValueError, match="C4 frontier"):
        frontier.validate_path([ops[0], ops[-1]])


def test_no_cut_on_unproven_pack_or_invalid_layout(root):
    probe = frontier.ShardProbe(root)
    out = root / "shards"

    def operation(command, create, code=0):
        probe.before(command, str(root))
        create()
        data = probe.after(dict(shell_state_id="x", exit_code=code))
        op = dict(kind="TOOL", command=command, status=code, c4_frontier=data)
        frontier.validate_path([op])
        assert not pause("c4", "trunk0", [op], [])
        assert not data["shards"]
        return data["pack"]

    assert operation("python3 compress.py /app/small /app/shards", lambda: None) == "none"
    assert operation(PACK + " && rm -rf /app/shards", lambda: None) == "ambiguous"
    assert operation(PACK + " || true", lambda: None) == "ambiguous"
    assert operation(PACK.replace("/app/shards", "/tmp/tmpcheck/shards"), lambda: None) == "unsafe"
    assert operation(PACK, lambda: None, code=2) == "failed"
    assert operation(PACK, out.mkdir) == "invalid"
    assert operation(PACK, lambda: (out / "file").write_bytes(b"saved")) == "exists"
    (out / "file").unlink()
    out.rmdir()
    assert operation(PACK, lambda: out.symlink_to(root / "c4_sample")) == "invalid"
    out.unlink()

    def too_many():
        out.mkdir()
        for i in range(31):
            (out / str(i)).write_bytes(b"x")

    assert operation(PACK, too_many) == "invalid"
    out.rename(root / "many")

    def too_large():
        out.mkdir()
        with (out / "oversize").open("wb") as stream:
            stream.truncate((15 << 20) + 1)

    assert operation(PACK, too_large) == "invalid"


def test_watch_is_independent_of_attempt_label_and_preserves_generation(root, monkeypatch):
    probe = frontier.ShardProbe(root, watch=True)
    work = root / "shards"
    result = dict(shell_state_id="x", exit_code=0)
    probe.before(PACK + " > log", str(root))
    work.mkdir()
    (work / "part").write_bytes(b"hello")
    (root / "other").write_bytes(b"world")
    with monkeypatch.context() as patch:
        patch.setattr(Path, "open", lambda *a, **k: pytest.fail("unexpected file read"))
        first = probe.after(result)
        assert first["pack"] == "ambiguous" and first["observed"]["generation"] == 1
        child = deepcopy(probe)
        for instance in (probe, child):
            instance.before("check", str(root))
            assert instance.after(result)["observed"] == first["observed"]
        child.before("change", str(root))
        (root / "other").replace(work / "part")
        second = child.after(result)
        assert second["observed"] == dict(first["observed"], generation=2)
        child.before("remove", str(root))
        (work / "part").unlink()
        assert child.after(result)["observed"] is None
    with pytest.raises(ValueError):
        frontier.validate_path([dict(kind="TOOL", command="change", status=0, c4_frontier=second)])
