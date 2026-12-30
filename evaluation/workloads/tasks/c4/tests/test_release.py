"""Check release business logic, old-page counters and the diagnostic boundary."""
import hashlib
import json
import shlex
import subprocess
import sys

import pytest

from evaluation.checkpoint.pages import COUNTERS
from evaluation.workloads.runner.audit import readbacks
from evaluation.workloads.runner.engine import graph_id, validate
from evaluation.workloads.runner.metrics import metrics
from evaluation.workloads.runner.vm.c4_residency import RESTORE
from evaluation.workloads.tasks.c4 import c4_release


def test_release_rejects_rehashed_cross_generation_substitution():
    waves = []
    for jobs, release in c4_release.waves():
        paths = [dict(id=name, parent=parent, save=save, ops=[
            dict(kind=k, command=cmd, timeout=900, expected="a" * 64, status=0) for k, cmd in actions
        ]) for name, parent, save, actions in jobs]
        waves.append(dict(paths=paths, release=release))
    graph = dict(schema=1, task="c4", strategy="bpo-release", capacity=8,
                 origin="controlled", waves=waves, digests_only=True)
    graph["digest"] = graph_id(graph)
    assert validate(graph) == 4
    assert [p["parent"] for p in paths] == [f"cut{i // 2}" for i in range(8)]
    paths[-1]["parent"] = "cut2"
    graph["digest"] = graph_id(graph)
    with pytest.raises(ValueError, match="wrong release branch"):
        validate(graph)


def test_delivery_and_independent_training_audit(tmp_path):
    # One training record and two validation records that cannot share an 8 MiB shard.
    rows, digest = [], hashlib.sha256()
    for i in range(1000):
        name = str(i)
        selected = int(hashlib.sha256(name.encode()).hexdigest(), 16) % 10 == 0
        if selected != bool(rows):
            continue
        data = name.encode().ljust(5 << 20 if selected else 12, b'.')
        sha = hashlib.sha256(data)
        with (tmp_path / ('valid-0.bin' if selected else 'train-0.bin')).open('ab') as f:
            rows.append([name, sha.hexdigest(), selected, f.tell(), len(data), sha.hexdigest()])
            f.write(data)
        digest.update(name.encode() + b'\0' + sha.digest())
        if len(rows) == 3:
            break
    (tmp_path / 'block-0.json').write_text(json.dumps(rows))

    def run(command):
        return subprocess.run(shlex.split(command), cwd=tmp_path, capture_output=True, text=True, check=True)

    assert run(c4_release.solve(0, 8)).stdout.split() == ['2', str(10 << 20)]
    run(c4_release.verify(0, 8))
    restore = [sys.executable, '-I', '-c', RESTORE.replace("Path('/app')", "Path('.')"), '1']
    result = subprocess.run(restore, cwd=tmp_path, capture_output=True, text=True, check=True)
    assert result.stdout.split() == ['3', str((10 << 20) + 12), digest.hexdigest()]
    (tmp_path / 'train-0.bin').write_bytes(b'x' * 12)
    assert subprocess.run(restore, cwd=tmp_path, capture_output=True).returncode != 0
    (tmp_path / 'delivery.json').write_text('[]')
    with pytest.raises(subprocess.CalledProcessError):
        run(c4_release.verify(0, 8))


def test_disposal_follows_own_parent_not_previous_sibling():
    flags = dict(handoff_mode='2', discard_handoff='Y')
    counters = dict(removed=3, installed=3, sent=3, acked=3, eligible=3)
    cache = dict(flags, discard_sample='0', discard_timeout='N', discard_reuse='N',
                 discard_counts=' '.join(str(counters.get(k, 0)) for k in COUNTERS),
                 dirty_gaps='N', full_overwrite='Y', gap_counts='0 0 0 0')
    events = [
        dict(kind='START', branch_id='root'),
        dict(kind='SNAPSHOT', branch_id='root', dax=dict(capture=dict(installed_pages=3))),
        dict(kind='FORK', branch_id='a', parent_branch_id='root'),
        dict(kind='SNAPSHOT', branch_id='a', dax=dict(capture=dict(installed_pages=4))),
        dict(kind='FORK', branch_id='b', parent_branch_id='root'),
        dict(kind='VERIFY', branch_id='b', guest_capabilities=dict(native_cache=cache)),
    ]
    receipt = dict(switches=flags, events=events)
    assert len(list(readbacks(receipt))) == 1
    events[-2]['parent_branch_id'] = 'a'
    with pytest.raises(ValueError, match='old-page'):
        list(readbacks(receipt))
    # Checkpoint fault injection uses separate sampled telemetry and its own audit.
    flags.update(discard_sample='128', discard_timeout='Y')
    cache.update(flags)
    assert len(list(readbacks(receipt))) == 1


@pytest.mark.parametrize("mode,discard", [("3", "Y"), ("3", "N"), ("0", "Y"), ("0", "N")])
def test_indexed_kernel_audits_disposal_independently_of_candidate_selection(mode, discard):
    flags = dict(handoff_mode=mode, discard_handoff=discard)
    n = 3 if discard == "Y" else 0
    stats = dict(removed=n, installed=n, eligible=n, sent=n, acked=n)
    stages = [6, 4, 5, 3] if mode == "3" else [0] * 4
    journal = [mode, *([0] * 13), *stages, 0]
    cache = dict(flags, discard_sample="0", discard_timeout="N", discard_reuse="N",
                 handoff_counts=" ".join(map(str, journal)), dirty_gaps="N", full_overwrite="Y",
                 discard_counts=" ".join(str(stats.get(k, 0)) for k in COUNTERS), gap_counts="0 0 0 0")
    server = dict(executable="/build/standard-kvm-indexed/integrated/cargo/release/server")
    events = [
        dict(kind="START", branch_id="root"),
        dict(kind="SNAPSHOT", branch_id="root", dax=dict(capture=dict(installed_pages=3))),
        dict(kind="FORK", branch_id="child", parent_branch_id="root"),
        dict(kind="VERIFY", branch_id="child", guest_capabilities=dict(native_cache=cache)),
    ]
    receipt = dict(switches={} if (mode, discard) == ("0", "N") else flags,
                   variant="C", evidence=dict(services=dict(server=server)), events=events)
    assert len(list(readbacks(receipt))) == 1
    with pytest.raises(ValueError, match="incomplete or mixed"):
        list(readbacks(receipt | dict(switches=dict(handoff_mode=mode))))
    with pytest.raises(ValueError, match="missing restored"):
        list(readbacks(receipt | dict(events=events[:-1])))
    if mode == "3":
        for bad in ([6, 4, 3, 3], [6, 4, 5, 2]):
            cache["handoff_counts"] = " ".join(map(str, journal[:14] + bad + [0]))
            with pytest.raises(ValueError, match="indexed installation"):
                list(readbacks(receipt))
        cache["handoff_counts"] = " ".join(map(str, journal))
    if receipt["switches"]:
        server["executable"] = server["executable"].replace("indexed", "wake")
        with pytest.raises(ValueError, match="indexed C build"):
            list(readbacks(receipt))


@pytest.mark.parametrize('field', ['release_cache', 'release_restored'])
def test_diagnostics_cannot_enter_cost_table(field):
    receipt = dict(status='PASS', service_cleanup=dict(verified=True), pre_run_backing_resident_bytes=0,
                   effective=dict(ksm=False, damon=True, body_direct_io=True, free_page_reporting=True,
                                  allow_internet_access=False), events=[{field: []}])
    with pytest.raises(ValueError, match='diagnostic'):
        metrics(receipt)
