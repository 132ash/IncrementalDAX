"""The parent suffix can run before its children without becoming their prefix."""
import pytest

from evaluation.ablation.analysis.fork_timing import _cut, _drop_fields, _paths, _prefix, _write


def test_cut_intervention_preserves_signed_change_and_unobserved_cells():
    def sample(value):
        return dict(meminfo_kib=dict(Cached=value, Dirty=2, Writeback=0, Shmem=4, Mapped=3))

    snapshot = dict(guest_drop=dict(before_sync=sample(9), after_sync=sample(10), after_drop=sample(12),
                                    rpc_ns=100, sync_ns=70, drop_ns=10, gap_ns=5,
                                    cached_reduction_kib=-2, cached_residual_kib=12))
    values = _drop_fields(snapshot, 'A-drop')
    assert values['cached_reduction_kib'] == -2 and values['after_drop.Cached_kib'] == 12
    assert _drop_fields({}, 'A') == dict.fromkeys(values)
    with pytest.raises(ValueError, match='intervention'):
        _drop_fields({}, 'A-drop')
    with pytest.raises(ValueError, match='intervention'):
        _drop_fields(snapshot, 'C')


def event(kind, branch, n, **kwargs):
    return dict(event_id=f'e{n}', branch_id=branch, kind=kind, payload=kwargs)


def tool(branch, n, turn, cmd, stderr=0):
    return dict(event('TOOL', branch, n, command=cmd, expected=dict(exit_code=0, stderr_bytes=stderr)),
                turn_id=turn)


def test_nested_cuts_use_the_inherited_depth_and_direct_children_only():
    a, b, c = 'g0-r1', 'g0-r2', 'g0-r3'
    weights = 'cp /opt/asb-input/model.safetensors /app/model_cache/sentiment_model/'
    api = "cat > /app/app.py <<'PY'"
    first = dict(event('SNAPSHOT', a, 3, checkpoint_id='one'), turn_id=1)
    second = dict(event('SNAPSHOT', b, 7, checkpoint_id='two'), turn_id=2)
    events = [
        event('START', a, 1), tool(a, 2, 1, 'ls'), first, tool(a, 4, 2, weights),
        event('FORK', b, 5, parent_branch_id=a, parent_turn_id=1, checkpoint_id='one'),
        tool(b, 6, 2, weights), second, tool(b, 8, 3, api),
        event('FORK', c, 9, parent_branch_id=b, parent_turn_id=2, checkpoint_id='two'),
        tool(c, 10, 3, 'ls'), tool(c, 11, 4, api),
    ]
    paths, children = _paths(events)
    before = _cut('hf', first, paths, children, set())
    assert before['before_task_write'] and before['children'] == b
    assert before['first_task_write_events'] == 'e4|e6'
    after = _cut('hf', second, paths, children, set())
    assert not after['before_task_write'] and after['children'] == c
    assert after['first_task_write_events'] == 'e6|e6'
    assert after['first_suffix_write_offsets'] == '1|2'
    assert after['depth_fraction'] == 2 / 3


def test_bpo_guide_must_match_verbatim():
    paths = {'g0-r1': [tool('g0-r1', 1, 1, 'a'), tool('g0-r1', 2, 2, 'b')]}
    meta = dict(task_id='task', branch_turn=2, guide=dict(prefix=['a', 'b']))
    guide = {'task': meta['guide']}
    assert _prefix(meta, paths, guide) == 'e1|e2'
    paths['g0-r1'][1]['payload']['command'] += '\n'
    with pytest.raises(ValueError, match='first two commands'):
        _prefix(meta, paths, guide)


def test_queries_and_unsuccessful_patch_do_not_count_as_core_writes():
    assert _write('c4', tool('b', 1, 1, 'cat pyproject.toml')) is None
    assert _write('c4', tool('b', 1, 1, "cat > /app/pyproject.toml <<'EOF'")) == 'create_pyproject'
    assert _write('xarray', tool('b', 2, 2, 'apply_patch <<PATCH\nPATCH\ngit diff --check', 51)) is None
    edit = "path = Path('xarray/core/dataset.py'); path.write_text(text)"
    assert _write('xarray', tool('b', 3, 3, edit)) == 'edit_source'


def test_storage_tracks_inherited_source_ids_and_replaced_slots():
    from evaluation.ablation.analysis.fork_timing import _storage

    def snapshot(kind, vm, n, *layers):
        sources = [dict(identity=[7, inode], live_bytes=size) for inode, size in [(10, 1000), *layers]]
        capture = dict(sources=sources, guest_root=dict(base_identity=[7, 10]), installed_pages=0,
                       handoff_ns=0, compaction=None)
        return dict(kind=kind, sandbox_id=vm, event_id=f'e{n}', dax=dict(capture=capture))

    rows = [snapshot('SNAPSHOT', 'parent', 1, (11, 256)),
            snapshot('SNAPSHOT', 'parent', 2, (11, 128), (12, 32)),
            snapshot('FORK', 'child', 3, (11, 256)),
            snapshot('SNAPSHOT', 'child', 4, (13, 32))]
    data = _storage(rows, True)
    assert list(data) == ['e1', 'e2', 'e4']
    assert [v['new_source_live_bytes'] for v in data.values()] == [256, 32, 32]
    assert data['e4']['new_source_identities'] == '7:13'
    assert data['e4']['installed_pages'] == 0
    upstream = _storage([dict(kind='SNAPSHOT', event_id='e1')], False)
    assert upstream['e1']['installed_pages'] is None and upstream['e1']['new_sources'] is None


def test_first_tool_lists_follow_child_order_and_exclude_inherited_prefix():
    from evaluation.ablation.analysis.fork_timing import _first_tools

    cut = dict(children='b|c', fork_events='e1|e2', cut_turn=1)
    paths, observed = {}, {}
    for i, branch in enumerate(('b', 'c'), 1):
        paths[branch] = [tool('a', 0, 1, 'ls'), tool(branch, i + 2, 2, 'ls')]
        observed[f'e{i}'] = dict(kind='FORK', branch_id=branch, end_ns=10)
        observed[f'e{i+2}'] = dict(kind='TOOL', branch_id=branch, start_ns=10, elapsed_ns=i,
                                     root_io_before=dict(diskseq=i, read_sectors=10, write_sectors=30),
                                     root_io_after=dict(diskseq=i, read_sectors=10+i, write_sectors=30))
    assert _first_tools(cut, paths, observed) == dict(first_tool_events='e3|e4', first_tool_ns='1|2',
                                                      first_tool_root_read_bytes='512|1024',
                                                      first_tool_root_write_bytes='0|0')
    observed['e3']['root_io_after']['diskseq'] += 1
    with pytest.raises(ValueError):
        _first_tools(cut, paths, observed)


def test_hf_proxies_exclude_config_imports_and_script_only_writes():
    from base64 import b64encode
    from evaluation.ablation.analysis.fork_timing import MODEL_DIR, MODEL_LOAD, _hf_proxies

    body = f'model_path = "{MODEL_DIR}"\nmodel = {MODEL_LOAD}model_path)'.encode()
    verify = (f'printf %s {b64encode(body).decode()} | base64 -d > /tests/test_outputs.py\n'
              'tests["test_model_downloaded"]()')
    load = f"path = '{MODEL_DIR}'\nmodel = {MODEL_LOAD}path)"
    events = [tool('a', 1, 1, "AutoConfig.from_pretrained('/opt/asb-input')"),
              tool('a', 2, 2, load),
              tool('a', 3, 3, "cat > /app/app.py <<'PY'\n" + load + '\nPY'),
              tool('a', 4, 4, 'nohup python -u /app/app.py &'),
              tool('a', 5, 5, 'curl http://127.0.0.1:5000/health'),
              event('VERIFY', 'a', 6, command=verify)]
    assert _hf_proxies(events) == [('a', 'load', 'e2', 'e2'), ('a', 'service', 'e4', 'e5'),
                                   ('a', 'verify', 'e6', 'e6')]
    with pytest.raises(ValueError, match='readiness'):
        _hf_proxies(events[:4])


def test_hf_proxies_distinguish_independent_writes_and_failed_polls():
    from evaluation.ablation.analysis.fork_timing import _hf_access

    command = 'cp /opt/asb-input/model.safetensors /app/model_cache/sentiment_model/'
    a = [tool('a', 1, 1, 'ls'), tool('a', 2, 2, command)]
    b = [a[0], tool('b', 3, 2, command)]
    paths = dict(a=a, b=b, c=a[:])
    observed = {f'e{i}': dict(observed=dict(exit_code=0), end_ns=5) for i in (2, 3)}
    observed.update(e4=dict(start_ns=8, end_ns=15, task_reward=1),
                    e5=dict(start_ns=9, end_ns=12, task_reward=1),
                    e6=dict(start_ns=10, end_ns=20, task_reward=1),
                    e7=dict(start_ns=6, end_ns=8, turn_id=3, observed=dict(exit_code=1)))
    proxies = [('a', 'service', 'e7', 'e7'), ('a', 'verify', 'e4', 'e4'),
               ('b', 'verify', 'e5', 'e5'), ('c', 'verify', 'e6', 'e6')]
    cut = dict(task_write_marker='copy_weights', cut_turn=1, parent='a', children='b', before_task_write=True)
    first = _hf_access(cut, paths, proxies, observed)
    assert first['hf_inherited_readers'] == ''
    assert first['hf_version_groups'] == 'e2=a+c|e3=b'
    assert first['hf_same_version_overlap_ns'] == 0
    assert first['hf_different_version_overlap_ns'] == 3
    assert first['hf_failed_tool_events'] == 'e7' and 'e7' not in first['hf_proxy_windows']
    second = _hf_access(dict(cut, cut_turn=2, children='c', before_task_write=False), paths, proxies, observed)
    assert second['hf_inherited_readers'] == 'a|c'
    assert second['hf_same_version_overlap_ns'] == second['hf_verify_overlap_ns'] == 5
    assert second['hf_different_version_overlap_ns'] == 0


def test_three_simultaneous_read_proxies_count_once_and_half_open_endpoints():
    from evaluation.ablation.analysis.fork_timing import _Window, _overlap

    windows = [_Window('a', 'v1', 'load', 'e1', 1, 8), _Window('b', 'v1', 'service', 'e2', 2, 8),
               _Window('c', 'v1', 'load', 'e3', 3, 9), _Window('a', 'v1', 'verify', 'e4', 8, 11),
               _Window('b', 'v1', 'verify', 'e5', 9, 11)]
    assert _overlap(windows) == dict(hf_same_version_overlap_ns=9, hf_different_version_overlap_ns=0,
                                     hf_tool_overlap_ns=6, hf_verify_overlap_ns=2, hf_peak_proxy_branches=3)
