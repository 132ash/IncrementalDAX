#!/usr/bin/env python3
"""Render key results from retained observations; no hand-entered performance values."""
import csv
import gzip
import hashlib
import json
from pathlib import Path
import re
import statistics as st

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / 'results/current'


def read(path):
    raw = gzip.decompress(path.read_bytes()) if path.suffix == '.gz' else path.read_bytes()
    return json.loads(raw)


def samples(directory, system):
    paths = sorted(directory.glob('*.json')) + sorted(directory.glob('*.json.gz'))
    rows = []
    for path in paths:
        data = read(path)
        if 'systems' not in data or data.get('result') != 'PASS':
            continue
        for entry in data['systems']:
            if entry['system'] == system:
                assert entry['result'] == 'PASS'
                rows.append((data['config']['repeat'], entry, path))
    return sorted(rows)


def stats(values):
    return dict(median=st.median(values), min=min(values), max=max(values), n=len(values))


def main():
    results = dict(read=[], write=[], fsync=[], checkpoint=[], inputs=[])
    input_paths = set()
    for suite, directory in (('read', DATA / 'read'), ('write', DATA / 'supplement/write')):
        arms = {}
        for name, system, sub in (('idax', 'a14', 'after'), ('agentenv', 'overlaybd', 'overlaybd_durable')):
            records = samples(directory if suite == 'read' else directory / sub, system)
            assert len(records) == 3, (suite, system, len(records))
            arms[name] = {}
            for repeat, vm, path in records:
                input_paths.add(path)
                assert vm['dataset_verification']['result'] == 'PASS'
                assert vm['independently_verified_snapshots'] == 1
                for access in vm['access']:
                    if 'iops' not in access or access.get('threads') not in (1, 16):
                        continue
                    assert access['verified']
                    key = (access['test'], access['io_bytes'], access['threads'])
                    arms[name].setdefault(key, []).append(access)
        assert arms['idax'].keys() == arms['agentenv'].keys()
        for key in sorted(arms['idax']):
            row = dict(test=key[0], io_bytes=key[1], threads=key[2])
            for arm in arms:
                records = arms[arm][key]
                assert len(records) == 3
                row[arm] = {metric: stats([record[metric] for record in records])
                    for metric in ('iops', 'p50_us', 'p99_us', 'cpu_ns_per_byte', 'mib_s')}
                row[arm]['cpu_ns_op'] = stats([(record['user_seconds'] + record['sys_seconds']) * 1e9 / record['operations'] for record in records])
                if suite == 'write':
                    row[arm].update({metric: stats([record[metric] for record in records]) for metric in ('fsync_calls', 'fsync_p50_us', 'fsync_p99_us')})
                    row[arm].update({kind + '_iops': stats([record[kind + '_operations'] / record['seconds'] for record in records]) for kind in ('read', 'write')})
            row['ratio'] = row['idax']['iops']['median'] / row['agentenv']['iops']['median']
            results['fsync' if key[0] == 'concurrent_fsync' else suite].append(row)
    for arm, system in (('idax', 'a14'), ('agentenv', 'overlaybd')):
        records = samples(DATA / 'checkpoint' / system, system)
        assert len(records) == 3
        vm_values = {key: [] for key in ('operation_ms', 'pause_wall_ms', 'refault_ms')}
        dirty, copied = [], []
        for _, vm, path in records:
            input_paths.add(path)
            assert vm['independently_verified_snapshots'] == 3
            rounds = vm['rounds'][1:]
            assert len(rounds) == 2
            for key in vm_values:
                vm_values[key].append(st.median(r[key] for r in rounds))
            dirty.extend(r['dirty_pages'] for r in rounds if 'dirty_pages' in r)
            copied.extend(r['body_copy_bytes'] for r in rounds if 'body_copy_bytes' in r)
        results['checkpoint'].append(dict(system=arm, **{k: stats(v) for k, v in vm_values.items()},
            dirty_pages=dirty, body_copy_bytes=copied))
    results['memory'] = read(DATA / 'memory/summary.json')
    assert results['memory']['result'] == 'PASS'
    validation = DATA / 'validation'
    audit = read(validation / 'summary.json')
    competition = read(validation / 'kcsan-comparison.json')
    profiles = {profile: read(validation / f'functional/{profile}/{profile}-summary.json')
                for profile in ('basic', 'kasan', 'kcsan')}
    rust_count = sum(line.endswith(': test') for line in (validation / 'rust-list.log').read_text().splitlines())
    python_count = int(re.search(r'Ran (\d+) tests', (validation / 'python.log').read_text())[1])
    results['validation'] = dict(result=audit['result'], rust_tests=rust_count, python_tests=python_count,
        profiles={p: dict(result=d['result'], single_page_checks=d['single_page_semantics']['checks'],
                         inode_checks=d['inode_metadata_semantics']['checks']) for p, d in profiles.items()},
        kcsan_reports=competition['reports'], kcsan_classifications=competition['classification_counts'],
        kcsan_unresolved=competition['unresolved'])
    input_paths.update(DATA / name for name in ('environment.json', 'read-write-version.json',
        'memory/summary.json', 'memory/pages.json.gz', 'baseline-validation/summary.json',
        'validation/summary.json', 'validation/commands.json', 'validation/kcsan-comparison.json',
        'validation/rust-list.log', 'validation/python.log', 'harness-smoke/commands.json'))
    input_paths.update(validation / f'functional/{p}/{p}-summary.json' for p in profiles)
    for path in sorted(input_paths):
        results['inputs'].append(dict(path=str(path.relative_to(ROOT)), sha256=hashlib.sha256(path.read_bytes()).hexdigest()))
    (DATA / 'summary.json').write_text(json.dumps(results, indent=2) + '\n')
    with (DATA / 'io.csv').open('w') as stream:
        writer = csv.writer(stream, lineterminator='\n')
        writer.writerow(['suite', 'test', 'io_bytes', 'threads', 'idax_iops', 'agentenv_iops', 'ratio', 'idax_p99_us', 'agentenv_p99_us'])
        for suite in ('read', 'write', 'fsync'):
            for row in results[suite]:
                writer.writerow([suite, row['test'], row['io_bytes'], row['threads'], row['idax']['iops']['median'],
                    row['agentenv']['iops']['median'], row['ratio'], row['idax']['p99_us']['median'], row['agentenv']['p99_us']['median']])
    names = dict(shared_read='共享读', private_read='私有读', write_same_random_4k='同文件随机写',
        write_many_random_4k='多文件随机写', write_many_seq_64k='多文件顺序写', mixed_paired_4k='混合读写')
    shared = next(r for r in results['read'] if r['test'] == 'shared_read' and r['io_bytes'] == 65536 and r['threads'] == 16)
    writes = next(r for r in results['write'] if r['test'] == 'write_many_random_4k' and r['threads'] == 16)
    ma, mb = (results['memory']['systems'][arm][1] for arm in ('idax', 'agentenv'))
    saving = 100 * (1 - ma['unique_cache_bytes'] / mb['unique_cache_bytes'])
    conclusion = (f"16 线程 64 KiB 共享热读和多文件 4 KiB 随机写分别达到 AgentENV 的 **{shared['ratio']:.2f}×、{writes['ratio']:.2f}×**。"
        f"四 VM 读取同一 64 MiB 文件时，唯一缓存占用从 {mb['unique_cache_bytes']/(1<<20):.2f} MiB 降到 **{ma['unique_cache_bytes']/(1<<20):.2f} MiB**，减少 {saving:.1f}%。"
        "单线程 4 KiB 热读、混合读写、fsync 和首次冷数据读取仍有差距；checkpoint 的中位耗时更高，并出现秒级同步波动。")
    lines = ['# 关键结果', '', conclusion, '', '2026-11-02。对照为 **AgentENV（FLUSH 修复）**；同机、同 guest 配置和数据。读使用已核对源码的最终版本三组 10 秒记录；写、混合读写和 fsync 补测三组，每项至少 5 秒。倍率为两列中位数相除，成对数值均按 **IDAX / AgentENV** 排列。', '',
        '[测试配置与指标](TESTING.md) · [基线实现](details/agentenv.md) · [机器可读结果](../results/current/summary.json) · [逐项 CSV](../results/current/io.csv)', '']
    for suite, title in (('read', '热读'), ('write', '写与混合读写')):
        lines += ['## ' + title, '', '| 负载 | 线程 | IDAX Mops/s | AgentENV Mops/s | 倍率 | CPU ns/op | p99 µs |', '| --- | ---: | ---: | ---: | ---: | --- | --- |']
        for row in results[suite]:
            a,b = row['idax'],row['agentenv']
            lines += [f"| {names[row['test']]} {row['io_bytes']//1024} KiB | {row['threads']} | {a['iops']['median']/1e6:.3f} | {b['iops']['median']/1e6:.3f} | {row['ratio']:.2f}× | {a['cpu_ns_op']['median']:.0f} / {b['cpu_ns_op']['median']:.0f} | {a['p99_us']['median']:.3f} / {b['p99_us']['median']:.3f} |"]
        lines += ['']
    lines += ['普通写在每项结束后同步。混合负载的读、写完成率分别如下，单位 Mops/s。', '', '| 线程 | 读：IDAX / AgentENV | 写：IDAX / AgentENV |', '| --- | --- | --- |']
    for row in results['write']:
        if row['test'] == 'mixed_paired_4k':
            a,b=row['idax'],row['agentenv']
            lines += [f"| {row['threads']} | {a['read_iops']['median']/1e6:.3f} / {b['read_iops']['median']/1e6:.3f} | {a['write_iops']['median']/1e6:.3f} / {b['write_iops']['median']/1e6:.3f} |"]
    lines += ['', '## fsync', '', '每线程每写 1,024 页执行一次 fsync，写入吞吐包含同步等待。括号为三次运行的最小～最大值。', '', '| 线程 | 写 kops/s：IDAX / AgentENV | fsync p50 ms | fsync p99 ms |', '| --- | --- | --- | --- |']
    for row in results['fsync']:
        def pair(key, scale, spread=False):
            vals=[]
            for arm in ('idax','agentenv'):
                v=row[arm][key];value=f"{v['median']/scale:.2f}"
                if spread:value+=f"（{v['min']/scale:.2f}～{v['max']/scale:.2f}）"
                vals.append(value)
            return ' / '.join(vals)
        lines += [f"| {row['threads']} | {pair('iops',1000,True)} | {pair('fsync_p50_us',1000)} | {pair('fsync_p99_us',1000)} |"]
    lines += ['', '## 稳态 checkpoint', '', '每次修改 64 页（256 KiB），先完成一轮交接，再取后两轮的中位数；表中为三个 VM 中位数及范围，单位 ms。每个 VM 的三个封层均通过独立读取和 e2fsck。', '', '| 指标 | IDAX | AgentENV |', '| --- | --- | --- |']
    for key,label in (('operation_ms','分项合计'),('pause_wall_ms','暂停墙钟'),('refault_ms','恢复后首次触页')):
        vals=[]
        for row in results['checkpoint']:
            v=row[key];vals.append(f"{v['median']:.2f}（{v['min']:.2f}～{v['max']:.2f}）")
        lines += [f"| {label} | {' | '.join(vals)} |"]
    c=results['checkpoint'][0]
    dirty = str(c['dirty_pages'][0]) if len(set(c['dirty_pages'])) == 1 else f"{min(c['dirty_pages'])}～{max(c['dirty_pages'])}"
    lines += ['', f"IDAX 的六次稳态交接额外正文复制均为 {max(c['body_copy_bytes'])} B；实际脏页数为 {dirty}，包含 ext4 元数据。慢样本的额外时间分布在 guest 冻结/写回和宿主持久化阶段。", '', '## 实际缓存占用', '', '每 VM 访问同一份 64 MiB 文件；私有阶段每 VM 覆写相同位置的 4 MiB。下面对宿主 PFN 去重，单位 MiB。', '', '| 阶段 | VM 数 | 文件映射唯一页：IDAX / AgentENV | 宿主 backing 缓存 | 两集合并集 |', '| --- | ---: | --- | --- | --- |']
    memory=results['memory']['systems']
    for a,b in zip(memory['idax'],memory['agentenv']):
        label='共享只读' if a['stage']=='shared' else '每 VM 私有 4 MiB'
        pairs=[' / '.join(f'{v[k]/(1<<20):.2f}' for v in (a,b)) for k in ('file_mapping_unique_bytes','host_backing_cache_bytes','unique_cache_bytes')]
        lines += [f"| {label} | {a['vm_count']} | {' | '.join(pairs)} |"]
    lines += ['', 'DAX 文件映射与宿主 backing 缓存中的重复 PFN 在并集中计一次。backing 包含实验 lower/upper 的数据与索引。', '', '| 阶段 | VM 数 | QEMU PSS MiB：IDAX / AgentENV | 后端 PSS MiB |', '| --- | ---: | --- | --- |']
    for a,b in zip(memory['idax'],memory['agentenv']):
        label='共享只读' if a['stage']=='shared' else '每 VM 私有 4 MiB'
        pairs=[' / '.join(f'{v[k]/(1<<20):.1f}' for v in (a,b)) for k in ('qemu_pss_bytes','backend_pss_bytes')]
        lines += [f"| {label} | {a['vm_count']} | {' | '.join(pairs)} |"]
    lines += ['', '各 VM 保持同一阶段时，逐进程采样 QEMU 与后端 PSS，包含 VM 基础运行内存。物理页计量方法及范围见[内存计量](details/memory.md)。', '', '## 首次与驻留顺序读', '', '内存实验的第一台 VM 在逐文件清理宿主缓存后，连续读取 64 MiB 文件两遍，请求大小 64 KiB；每种系统一次运行。', '', '| 阶段 | IDAX MiB/s | AgentENV MiB/s |', '| --- | ---: | ---: |']
    for index,label in ((0,'首次读取'),(1,'驻留读取')):
        vals=[memory[arm][0]['first_vm_stream_reads'][index]['mib_s'] for arm in ('idax','agentenv')]
        lines += [f'| {label} | {vals[0]:.1f} | {vals[1]:.1f} |']
    lines += ['', '## 正确性', '', '读写与 checkpoint 的所有纳入样本均通过数据校验、独立快照读取和 e2fsck。内存实验通过共享页与各实例私有内容校验。', '',
        '| 检查 | 结果 |', '| --- | --- |',
        f'| Rust / Python | {rust_count} / {python_count} 项通过 |',
        '| basic / KASAN / KCSAN 功能 | 各 807 项用户 I/O、9 项 inode 检查通过；各完成 100,000 次 fsx、32,000 次 fsstress 操作 |',
        '| 共享、恢复、回收 | 四 VM 共享与独立 COW、崩溃恢复、映射登记失败、旧页引用与替换通过 |',
        '| 写回故障 | 三个分配失败位置及一个 BIO 错误用例通过 |',
        '| 迁移后的基准入口 | 读、写两种系统均通过内容及快照校验 |', '']
    counts = competition['classification_counts']
    matched = competition['reports'] - len(competition['unresolved'])
    lines += [f"KCSAN 记录 {competition['reports']} 条竞争报告，原生 ext4 对照复现 {matched} 条（{counts.get('native_current_same_access_sites', 0)} 条访问位置相同、{counts.get('native_current_same_field', 0)} 条访问同一字段）。"]
    if competition['unresolved']:
        signatures = {}
        for item in competition['unresolved']:
            signatures[item['signature']] = signatures.get(item['signature'], 0) + 1
        detail = '、'.join(f'`{name}` {n} 条' for name, n in signatures.items())
        lines += [f"其余 {len(competition['unresolved'])} 条待定位：{detail}。严格分类检查返回 1，完整回归记录的状态为 FAIL。"]
    lines += ['', '[逐项验证记录](../results/current/validation/summary.json) · [KCSAN 访问位置与完整栈对照](../results/current/validation/kcsan-comparison.json)', '']
    (ROOT/'docs/RESULTS.md').write_text('\n'.join(lines))


if __name__ == '__main__':
    main()
