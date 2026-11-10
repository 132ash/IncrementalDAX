"""Render the supplemented P20 comparison without hand-copied measurements."""
import csv
from pathlib import Path

MIB = 1 << 20
LABELS = {'idax': 'IDAX', 'overlaybd': 'OverlayBD'}
VARIANTS = {'mapped': '按需首次写', 'pool-range': '普通页准备', 'pool-huge': '大页准备',
    'hot': '重复写', 'unmapped': '按需／无 mmap', 'empty-ptes': '按需／空 PTE',
    'pool-huge-unmapped': '大页准备／无 mmap', 'pool-huge-empty-ptes': '大页准备／空 PTE'}


def value(group, key, default=None):
    return group.get('values', {}).get(key, {}).get('median', default) if group else default


def fmt(group, key, scale=1, digits=2, spread=False):
    field = group.get('values', {}).get(key) if group else None
    if field is None:
        return '—'
    text = f"{field['median']/scale:.{digits}f}"
    if spread:
        text += f" [{field['minimum']/scale:.{digits}f}–{field['maximum']/scale:.{digits}f}]"
    return text


def table(headers, rows):
    return '\n| ' + ' | '.join(headers) + ' |\n| ' + ' | '.join(['---']*len(headers)) + ' |\n' + ''.join(
        '| ' + ' | '.join(map(str, row)) + ' |\n' for row in rows) + '\n'


def render(data, output):
    output = Path(output)
    output.mkdir(parents=True, exist_ok=True)
    intro = ('数据来自 [current.json](../evidence/current.json)，补测于 2026-11-09，P20 文件系统及产物版本见'
             '[配置表](../history/20261109/CONFIGURATIONS.md)。数值为独立轮次的中位数，方括号为最小–最大值；'
             'N 列为实际轮数：主要条件三轮，部分映射消融、冷读和混合条件两轮。'
             '延迟为各轮分位数的中位数，每轮数据另存证据和 CSV。\n\n')
    def write(system, variant, size=4096):
        return data['groups'].get(f'current/{system}/{variant}/{size}/durable/shared/checkpoint/none')
    first, hot, baseline, baseline_hot = (write('idax', 'pool-huge'), write('idax', 'hot'),
                                         write('overlaybd', 'mapped'), write('overlaybd', 'hot'))
    difference = value(first, 'write_ms') - value(baseline, 'write_ms')
    private_gap = value(hot, 'write_ms') - value(baseline_hot, 'write_ms')
    idax_transition = value(first, 'write_ms') - value(hot, 'write_ms')
    overlay_transition = value(baseline, 'write_ms') - value(baseline_hot, 'write_ms')
    io = '# 读写性能\n\n' + intro
    io += '## 首次写与重复写\n\n256 MiB 文件、4 KiB 请求，共同预读；重复写先预写、fsync 并读回。Python 驱动计时覆盖循环、输入构造与内容 oracle 更新。\n'
    io += table(['对象', 'N', '准备 ms', '写入 ms [范围]', '准备＋写入 ms', 'MiB/s', '写线程 CPU ms', 'KVM 缺页'], [
        [LABELS[system]+' '+VARIANTS[variant], len(g['samples']), fmt(g,'preparation_ms'), fmt(g,'write_ms',spread=True),
         fmt(g,'preparation_write_ms'), f'{256000/value(g,"write_ms"):.1f}', fmt(g,'guest_write_cpu_ms'), fmt(g,'write_kvm_faults',digits=0)]
        for system, variant in [('idax','mapped'),('idax','pool-range'),('idax','pool-huge'),('idax','hot'),('overlaybd','mapped'),('overlaybd','hot')]
        if (g := write(system, variant))])
    io += '## 4 KiB 差距的 breakdown\n\n'
    io += table(['观测差值', 'ms', '含义'], [
        ['IDAX 首次 − IDAX 重复', f'{idax_transition:.2f}', '同一实现中首次转换的附加成本'],
        ['OverlayBD 首次 − OverlayBD 重复', f'{overlay_transition:.2f}', '页缓存首次变脏等附加成本'],
        ['IDAX 重复 − OverlayBD 重复', f'{private_gap:.2f}', '已激活写路径的差距'],
        ['首次转换附加成本的差异', f'{idax_transition-overlay_transition:.2f}', '前两行相减'],
        ['首次写总差距', f'{difference:.2f}', '转换附加差异＋重复写路径差距']])
    io += '以上为首次／重复写中位数的差值分解。\n\n'
    ablations = [(variant, write('idax', variant)) for variant in ('pool-huge','pool-huge-unmapped','pool-huge-empty-ptes','hot')]
    io += table(['IDAX 条件（相同请求与目标池准备）', 'N', '写入 ms [范围]', '相对保留 mmap 减少 ms'], [
        [VARIANTS[variant], len(g['samples']), fmt(g,'write_ms',spread=True), f'{value(first,"write_ms")-value(g,"write_ms"):.2f}']
        for variant, g in ablations if g])
    no_map = write('idax','pool-huge-unmapped')
    if no_map:
        io += '空 PTE 保留 VMA 和首次写快捷入口；关闭 mmap 后改走一般写入口。\n\n'
    io += '### 正式写入窗口的转换计数\n'
    io += table(['IDAX 条件','N','消费准备页','未准备路径','旧内容复制 B','索引原位转换','索引回退'],[
        [VARIANTS[variant],len(g['samples']),*[fmt(g,'transition_'+k,digits=0) for k in
            ('consumed','unprepared','old_bytes','index_converted','index_fallback')]]
        for variant in ('mapped','pool-range','pool-huge','pool-huge-unmapped','pool-huge-empty-ptes')
        if (g:=write('idax',variant))])
    io += '路径分析见[瓶颈与原因](../history/20261109/BOTTLENECKS.md)。\n\n'
    mechanisms = [d for d in data['diagnostics'] if d.get('diagnostic') == 'mechanism']
    if mechanisms:
        names = sorted(set().union(*(d.get('mechanism_calls', {}) for d in mechanisms)))
        io += '### 独立机制计数与 CPU 栈\n'
        io += table(['机制调用', *[f"{d['size']//1024} KiB" for d in mechanisms]], [
            [name, *[d.get('mechanism_calls', {}).get(name, '—') for d in mechanisms]] for name in names])
        io += table(['请求', '消费准备页', '未准备路径', '旧内容复制 B', '索引原位转换', '索引回退', 'TLB flush'], [
            [d['size']//1024, *[d.get('transition_delta',{}).get(k,'—') for k in ('consumed','unprepared','old_bytes','index_converted','index_fallback')],
             d.get('application_tracepoint_counts',{}).get('tlb/tlb_flush','—')] for d in mechanisms])
    profiles = [d for d in data['diagnostics'] if 'profile' in d]
    if profiles:
        io += table(['条件／请求', '内核样本数', 'PTE 维护 %', '填充／发布 %', '其他 %'], [
            [f"{VARIANTS.get(d.get('variant'),d.get('variant'))}／{d['size']//1024} KiB", d['profile']['samples'],
             *[f"{100*d['profile']['categories'].get(k,0)/max(1,d['profile']['samples']):.1f}" for k in ('pte_maintenance','private_fill_publish')],
             f"{100*(d['profile']['samples']-sum(d['profile']['categories'].get(k,0) for k in ('pte_maintenance','private_fill_publish')))/max(1,d['profile']['samples']):.1f}"] for d in profiles])
        io += 'CPU 栈以 997 Hz 采集应用线程内核样本，表中为互斥分类占比。\n\n'
    allocation = [d for d in data['diagnostics'] if 'conversion_allocations' in d]
    for d in allocation:
        io += (f"分配诊断记录 {d['allocation_events']} 个应用线程分配事件，其中 IDAX 转换路径为 **{d['conversion_allocations']}**；"
               '原始 trace 与完整性检查随证据保存。\n\n')
    latencies = [d for d in data['diagnostics'] if 'syscalls' in d]
    if latencies:
        io += '### 4 KiB 逐调用延迟诊断\n'
        io += table(['对象', '调用数', 'P50 μs', 'P95 μs', 'P99 μs'], [
            [LABELS[d['system']]+' '+VARIANTS[d['variant']], d['syscalls']['count'],
             *[f"{d['syscalls'][k]:.3f}" for k in ('p50_us','p95_us','p99_us')]] for d in latencies])
        io += '逐调用延迟由独立 Python 包装器诊断采集。\n\n'
    io += '## 请求大小与映射条件\n'
    io += table(['系统／状态', '请求 KiB', 'N', '准备 ms', '写入 ms [范围]', '准备＋写入 ms', '预写＋fsync ms'], [
        [LABELS[system]+' '+VARIANTS[variant], size//1024, len(g['samples']), fmt(g,'preparation_ms'),
         fmt(g,'write_ms',spread=True),fmt(g,'preparation_write_ms'),fmt(g,'prewrite_ms')]
        for system in ('idax','overlaybd') for variant in VARIANTS for size in (4096,65536,262144)
        if (g := write(system,variant,size))])
    io += '## 共享／私有热读\n\n总数据 256 MiB，每条件 3 s；同文件与四文件分别比较。带宽为 MiB/s，延迟为 μs。\n'
    read_rows, write_rows, cold_rows, sync_rows = [], [], [], []
    for key, g in data['io_groups'].items():
        system, layout, workload, size, threads, pass_number = key.split('/')
        if system != 'idax':
            continue
        other = data['io_groups'].get('/'.join(['overlaybd',layout,workload,size,threads,pass_number]))
        if not other:
            continue
        quantiles = lambda sample: '/'.join(fmt(sample,k,digits=3) for k in ('p50_us','p95_us','p99_us'))
        row = [f'{layout}/{workload}', int(size)//1024, threads, f"{len(g['samples'])}/{len(other['samples'])}", fmt(g,'mib_s',spread=True), fmt(other,'mib_s',spread=True),
               f'{value(g,"mib_s")/value(other,"mib_s"):.2f}',quantiles(g),quantiles(other)]
        if workload in ('shared_read','private_read'):
            read_rows.append(row)
        elif workload == 'stream_read':
            cold_rows.append([layout,pass_number,f"{len(g['samples'])}/{len(other['samples'])}",fmt(g,'seconds',scale=.001,spread=True),fmt(other,'seconds',scale=.001,spread=True),
                fmt(g,'kvm_pf_taken',digits=0),fmt(other,'kvm_pf_taken',digits=0),
                fmt(g,'qemu_read_bytes',MIB),fmt(other,'backend_read_bytes',MIB)])
        elif workload == 'concurrent_fsync':
            sync_rows.append([threads,fmt(g,'mib_s',spread=True),fmt(other,'mib_s',spread=True),
                '/'.join(fmt(g,k,scale=1000,digits=3,spread=k=='fsync_p99_us') for k in ('fsync_p50_us','fsync_p95_us','fsync_p99_us')),
                '/'.join(fmt(other,k,scale=1000,digits=3,spread=k=='fsync_p99_us') for k in ('fsync_p50_us','fsync_p95_us','fsync_p99_us')),
                fmt(g,'writeback_fsync_bio_wait_ns',1e6),fmt(g,'writeback_fsync_wait_ns',1e6),fmt(g,'backend_write_bytes',MIB),fmt(other,'backend_write_bytes',MIB)])
        else:
            write_rows.append(row)
    headers = ['布局／工作负载','KiB','线程','N（IDAX/OBD）','IDAX 带宽 [范围]','OverlayBD 带宽 [范围]','带宽比','IDAX P50/P95/P99','OverlayBD P50/P95/P99']
    io += table(headers, read_rows)
    io += '## 并发写与混合访问\n\n这些条件已在两边完整预写、fsync，主要比较持续访问与并发扩展。`mixed_50_50_4k` 严格 50/50；`mixed_paired_4k` 为共享区间的配对线程。\n'
    io += table(headers, write_rows)
    io += '## 冷读与第二遍\n\n64 MiB 文件、64 KiB 顺序读取。第 0 遍在缓存清理后执行，第 1 遍紧随其后；宿主层文件按 device/inode 去重。\n'
    io += table(['布局','遍','N（IDAX/OBD）','IDAX ms [范围]','OverlayBD ms [范围]','IDAX KVM fault','OverlayBD KVM fault','IDAX QEMU 读 MiB','OverlayBD 后端读 MiB'], cold_rows)
    io += '来源页映射分析见[瓶颈与原因](../history/20261109/BOTTLENECKS.md)。\n\n'
    io += '## 固定同步量\n\n512 MiB、128 次 fsync，延迟单位 ms。BIO／执行者等待是跨线程累计值。\n'
    io += table(['线程','IDAX MiB/s [范围]','OverlayBD MiB/s [范围]','IDAX fsync P50/P95/P99 [P99 范围]','OverlayBD fsync P50/P95/P99 [P99 范围]',
                 'IDAX BIO 等待 ms','IDAX 执行者等待 ms','IDAX 后端记账写 MiB','OverlayBD 后端记账写 MiB'],sync_rows)
    io += '以下为独立 cgroup IO 诊断：进程记账来自 `/proc/PID/io`，块层写出来自 sda 的 `io.stat`。\n'
    if data.get('io_accounting'):
        io += table(['系统','线程','进程记账写 MiB','sda 块层写 MiB','sda 写请求数','平均请求 KiB'],[
            [LABELS[r['system']],r['threads'],f"{r['processes']['backend']['write_bytes']/MIB:.2f}",
             f"{r['devices']['8:0']['wbytes']/MIB:.2f}",r['devices']['8:0']['wios'],
             f"{r['devices']['8:0']['wbytes']/max(1,r['devices']['8:0']['wios'])/1024:.2f}"]
            for r in data['io_accounting']['samples']])
        io += '每条件一次诊断，计数范围为实验 cgroup。\n\n'
    io += '## 性能落后条件的定位依据\n\n'
    slow = []
    for key,g in data['io_groups'].items():
        if not key.startswith('idax/') or '/stream_read/' in key:
            continue
        other = data['io_groups'].get(key.replace('idax/','overlaybd/',1))
        if other and value(g,'mib_s') < value(other,'mib_s')*.95:
            slow.append([key.removeprefix('idax/').removesuffix('/None'),
                f'{value(g,"mib_s")/value(other,"mib_s"):.2f}',fmt(g,'cpu_ns_per_byte',digits=3),fmt(other,'cpu_ns_per_byte',digits=3),
                fmt(g,'backend_cpu_ms'),fmt(g,'kvm_pf_taken',digits=0)])
    io += table(['条件','IDAX/OverlayBD 带宽','IDAX CPU ns/B','OverlayBD CPU ns/B','IDAX 服务 CPU ms','IDAX KVM fault'],slow)
    io += 'guest 路径与同步长尾分析见[瓶颈与原因](../history/20261109/BOTTLENECKS.md)。\n'
    access_profiles = [(d,p) for d in data['diagnostics'] for p in d.get('access_profiles',[])
        if p['threads']==1 and p['io_bytes']==4096 and
        p['workload'] in ('shared_read','private_read','write_same_random_4k')]
    if access_profiles:
        io += '### 单线程 4 KiB 的独立内核 CPU 栈\n\n每条件一次诊断，997 Hz；列出前三项叶函数及样本占比。\n'
        io += table(['对象／布局','工作负载','内核样本数','前三项叶函数（占比）'],[
            [LABELS[d['system']]+'/'+d['layout'],p['workload'],p['samples'],
             '；'.join(f"`{name}` {count/max(1,p['samples'])*100:.1f}%" for name,count in
                      sorted(p['leaves'].items(),key=lambda item:-item[1])[:3])]
            for d,p in access_profiles])
        counters = [c for d in data['diagnostics'] for c in d.get('access_counters',[]) if c['event']!='cpu_clock']
        unavailable = [c for c in counters if c['available_tasks']!=c['tasks'] or not c['running_ns']]
        io += (f'硬件计数共 {len(counters)} 组，其中 {len(unavailable)} 组未完整可用；'
               'errno、available_tasks、enabled/running 时间保存在原始记录中。\n\n')

    memory = '# 内存占用\n\n' + intro
    memory += ('## 1／4 VM 的实际物理驻留\n\n每 VM 64 MiB 文件，共享同一来源；各写同一位置的 4 MiB。'
               'N 是该阶段样本数，1 VM shared 同时包含独立 1 VM 实验与 4 VM 实验启动第一个 VM 时的观测。单位 MiB。\n')
    memory += table(['系统','VM','阶段','N','文件映射并集','宿主层缓存','池驻留','映射∩层','池∩层','总 PFN 并集 [范围]',
                     'QEMU PSS','后端 PSS','控制器 PSS'], [
        [LABELS[system],vms,stage,len(g['samples']),*[fmt(g,k,MIB,spread=k=='unique_cache_bytes') for k in
            ('file_mapping_unique_bytes','host_backing_cache_bytes','pool_resident_bytes','mapping_backing_overlap_bytes',
             'pool_backing_overlap_bytes','unique_cache_bytes','qemu_pss_bytes','backend_pss_bytes','controller_pss_bytes')]]
        for key,g in data['memory_groups'].items() for system,vms,stage in [key.split('/')]])
    memory += 'PFN 并集包含文件映射、宿主数据层、索引／JSON 缓存和池页；PSS 描述各进程整体驻留。KSM=0，QEMU mem-merge=off。\n\n## 256 MiB 准备成本\n'
    memory += table(['指标','三轮中位数 [范围]'],[[label,fmt(first,key,scale,spread=True)] for label,key,scale in
        [('准备 ms','preparation_ms',1),('guest 准备 CPU ms','guest_preparation_cpu_ms',1),
         ('新增池驻留 MiB','preparation_resident_bytes',MIB),('描述符及登记 MiB','preparation_metadata_bytes',MIB),
         ('实际大页覆盖 MiB','prepared_huge_bytes',MIB),('大页错误数','preparation_huge_errors',1)]])
    memory += '## 准备比例与实际消费\n\n64 MiB 单 VM 文件；消费比例相对于已准备范围。保留 mmap，经 fsync 后观测消费，再封存；以下按阶段展示待用数、描述符及池驻留。\n'
    memory += table(['准备 %','消费 %','动作','阶段','N','待用页','消费页累计','取消页累计','guest 元数据 MiB','池 MiB [范围]','PFN 并集 MiB'],[
        [percent,consume,action,stage,len(g['samples']),fmt(g,'transition_pending',digits=0),fmt(g,'transition_consumed',digits=0),
         fmt(g,'transition_cancelled',digits=0),fmt(g,'guest_metadata_bytes',MIB),fmt(g,'pool_resident_bytes',MIB,spread=True),fmt(g,'unique_cache_bytes',MIB)]
        for key,g in data['preparation_groups'].items() for percent,consume,action,stage in [key.split('/')]
        if stage in ('pool-prepared','pool-consumed','pool-sealed') and action == 'none'])
    memory += '## 引用释放、文件操作与压力\n'
    memory += table(['动作','阶段','待用页','元数据 MiB','池 MiB [范围]','PFN 并集 MiB','释放操作 ms','压力 MiB'],[
        [action,stage,fmt(g,'transition_pending',digits=0),fmt(g,'guest_metadata_bytes',MIB),fmt(g,'pool_resident_bytes',MIB,spread=True),
         fmt(g,'unique_cache_bytes',MIB),fmt(g,'preparation_release_ms'),fmt(g,'preparation_pressure_bytes',MIB)]
        for key,g in data['preparation_groups'].items() for percent,consume,action,stage in [key.split('/')]
        if action != 'none' and stage in ('pool-consumed','release-'+action,'pool-sealed')])
    memory += 'pending 记录 guest 待用对象，池驻留记录实际物理页。`pressure` 为 guest 匿名分配；`host-pressure` 为实验 cgroup 内的主动回收，请求 64 MiB、swappiness=0。\n'
    memory += table(['动作','N','guest pgscan_direct','guest pgsteal_direct','宿主 pgscan','宿主 pgsteal','宿主 file 减少 MiB','宿主 shmem 减少 MiB','池 MiB'],[
        [action,len(g['samples']),fmt(g,'preparation_reclaim_delta_pgscan_direct',digits=0),
         fmt(g,'preparation_reclaim_delta_pgsteal_direct',digits=0),
         f"{value(g,'host_reclaim_delta_statistics_pgscan',0):.0f}" if action=='host-pressure' else '—',
         f"{value(g,'host_reclaim_delta_statistics_pgsteal',0):.0f}" if action=='host-pressure' else '—',
         f"{(-value(g,'host_reclaim_delta_statistics_file',0))/MIB:.2f}" if action=='host-pressure' else '—',
         f"{(-value(g,'host_reclaim_delta_statistics_shmem',0))/MIB:.2f}" if action=='host-pressure' else '—',
         fmt(g,'pool_resident_bytes',MIB)]
        for key,g in data['preparation_groups'].items() for percent,consume,action,stage in [key.split('/')]
        if action in ('pressure','host-pressure') and stage=='release-'+action])
    if data.get('host_pressure_pilot'):
        observations=data['host_pressure_pilot']['observations']
        before=next(r for r in observations if r['stage']=='pool-consumed')
        after=next(r for r in observations if r['stage']=='release-host-pressure')
        reclaim=after['host_reclaim']
        old,new=reclaim['before']['statistics'],reclaim['after']['statistics']
        memory += (f"独立宿主回收 pilot（N=1）扫描／回收 {new['pgscan']-old['pgscan']}／{new['pgsteal']-old['pgsteal']} 页，"
                   f"普通 file 计数减少 {(old['file']-new['file'])/MIB:.2f} MiB，shmem 减少 {(old['shmem']-new['shmem'])/MIB:.2f} MiB；"
                   f"池驻留为 {before['pool_resident_bytes']/MIB:.2f} → {after['pool_resident_bytes']/MIB:.2f} MiB。"
                   '回收范围为本次实验 cgroup。\n\n')
    if data.get('publisher_memory'):
        from statistics import median
        probes=data['publisher_memory']['samples']
        memory += '## 发布 worker 的独立堆诊断\n\n256 MiB ext4／64 MiB 文件 catalog，三个新进程分别预加载并执行 trim。\n'
        memory += table(['阶段','PSS MiB','活跃堆对象 MiB','空闲堆地址空间 MiB'],[
            [stage,*[f'{median(r[stage][k] for r in probes)/MIB:.2f}' for k in ('Pss','live_heap_bytes','free_heap_bytes')]]
            for stage in ('before','loaded','trimmed')])
        memory += (f"`malloc_trim(0)` 用时中位数 {median(r['trim_ms'] for r in probes):.2f} ms；整理后再次预加载命中同一缓存，内容长度保持一致。"
                   '正式多 VM 测量使用常规分配器行为；堆驻留原因见[瓶颈分析](../history/20261109/BOTTLENECKS.md)。\n')

    checkpoint = '# checkpoint 开销\n\n' + intro
    checkpoint += '每 VM 连续两代，代号 2／3，各三轮。prepared 先完成 fsync＋来源登记，immediate 写完即切分。常规 immediate 第 3 代包含上一轮恢复后的 3 s 混合写；纯小修改对应第 2 代。\n\n## durable 暂停与确认\n'
    durable_rows = []
    for key,g in data['checkpoint_groups'].items():
        system,kind,completion,generation = key.split('/')
        if system != 'idax' or completion != 'durable': continue
        other = data['checkpoint_groups'].get(f'overlaybd/{kind}/durable/{generation}')
        if other:
            durable_rows.append([kind,generation,len(g['samples']),fmt(g,'pre_sync_and_stage_ms'),fmt(other,'pre_sync_and_stage_ms'),
                fmt(g,'pause_wall_ms',spread=True),fmt(other,'pause_wall_ms',spread=True),fmt(g,'request_to_durable_ack_ms'),fmt(other,'request_to_durable_ack_ms')])
    checkpoint += table(['场景','代','N','IDAX 预同步/登记 ms','OverlayBD 预同步 ms','IDAX 暂停 ms [范围]',
                         'OverlayBD 暂停 ms [范围]','IDAX 请求→持久 ACK ms','OverlayBD 请求→持久 ACK ms'],durable_rows)
    checkpoint += 'durable ACK 止于 guest 收到安装描述，暂停止于安装／解冻完成，因此 ACK 时间可略短于暂停。\n\n'
    checkpoint += '### 切分时的实际待写出量\n\nIDAX 脏页来自请求前计数；checkpoint 写出量来自 guest 块设备计数，含文件系统元数据。恢复后的混合访问会改变下一代脏数据量。\n'
    checkpoint += table(['场景／代','IDAX 脏页 MiB','IDAX checkpoint 写 MiB','OverlayBD checkpoint 写 MiB'],[
        [kind+'/'+generation,fmt(g,'writeback_before_dirty_pages',256),fmt(g,'checkpoint_write_bytes',MIB),
         fmt(data['checkpoint_groups'].get(f'overlaybd/{kind}/durable/{generation}'),'checkpoint_write_bytes',MIB)]
        for key,g in data['checkpoint_groups'].items() for system,kind,completion,generation in [key.split('/')]
        if system=='idax' and completion=='durable'])
    checkpoint += '## 同一首次写样本：预读完成后的准备至确认\n\n起点为共同预读完成后的目标池准备，终点为调用者收到持久确认。\n'
    checkpoint += table(['对象','准备 ms','写入 ms','暂停 ms','写完→持久 ACK ms','准备开始→持久 ACK ms [范围]'],[
        [LABELS[system]+' '+VARIANTS[variant],*[fmt(g,k,spread=k=='preparation_to_durable_ms') for k in
            ('preparation_ms','write_ms','pause_wall_ms','write_end_to_durable_ack_ms','preparation_to_durable_ms')]]
        for system,variant in [('idax','mapped'),('idax','pool-huge'),('idax','hot'),('overlaybd','mapped'),('overlaybd','hot')]
        if (g:=write(system,variant))])
    checkpoint += '## 暂停成本分项\n\nguest／host 顶层区间互斥，剩余为协议与未插桩时间；各列独立取中位数，CSV 保留逐轮分项。\n'
    checkpoint += table(['场景／代','guest 顶层 ms','host 顶层 ms','协议／未插桩 ms','恢复后维护 ms'],[
        [key,*[fmt(g,k) for k in ('pause_guest_work_ms','pause_host_work_ms','pause_protocol_and_uninstrumented_ms','post_resume_maintenance_ms')]]
        for key,g in data['checkpoint_groups'].items()])
    checkpoint += '以下为子项计时；runtime update 与 cache release 位于恢复后，预登记收尾位于切分请求前。\n'
    checkpoint += table(['场景／代','guest prepare ms','预登记收尾 ms','detach ms','host stage finalize ms','host commit ms',
                         '恢复后 cache release ms','恢复后 runtime update ms','install ms','thaw ms'],[
        [key,*[fmt(g,k) for k in ('prepare_ms','trajectory_runtime_stage_drain_ms','detach_ms','host_ms_stage_finalize','host_ms_commit',
            'host_ms_release_writeback_cache','host_ms_runtime_update','install_ms','thaw_ms')]]
        for key,g in data['checkpoint_groups'].items() if key.startswith('idax/') and '/durable/' in key])
    checkpoint += '## memory：恢复、后台持久化与下一代同步\n\n恢复后立即对一页 COW 并 fsync，测量前代持久化依赖；随后执行读取验证与 3 s 混合访问。\n'
    checkpoint += table(['场景／代','暂停 ms [范围]','memory ACK ms','确认文件已写 ms','服务确认 ms','调用者 durable ACK ms',
                         '下一代 fsync ms [范围]','服务依赖等待 ms'],[
        [key,fmt(g,'pause_wall_ms',spread=True),fmt(g,'request_to_memory_ack_ms'),fmt(g,'request_to_ack_saved_ms'),
         fmt(g,'request_to_service_confirmed_ms'),fmt(g,'request_to_durable_ack_ms'),fmt(g,'next_fsync_ms',spread=True),
         fmt(g,'next_generation_dependency_wait_ms')]
        for key,g in data['checkpoint_groups'].items() if '/memory/' in key])
    checkpoint += 'memory 的请求至持久确认由 guest prepare／dump 时长与宿主 PREPARED→ACK 时长相加，完整定义见[配置](../history/20261109/CONFIGURATIONS.md)。\n\n'
    checkpoint += table(['场景／代','发布准备开始→恢复 ms [范围]','发布准备开始→durable ACK ms [范围]','恢复后混合 MiB/s','P50/P95/P99 μs'],[
        [key,fmt(g,'publication_preparation_to_resume_ms',spread=True),fmt(g,'publication_preparation_to_durable_ms',spread=True),
         fmt(g,'post_resume_mixed_mib_per_second'),'/'.join(fmt(g,'post_resume_mixed_'+p+'_ns',1000,3) for p in ('p50','p95','p99'))]
        for key,g in data['checkpoint_groups'].items() if '/memory/' in key])
    checkpoint += '发布准备周期第 2 代包含启动／预读，第 3 代从准备下一代发布对象开始；恢复时刻采用宿主接收 guest 事件的时间。\n\n## 恢复后的逐页触读与完整复制\n\n逐页触读每页 1 字节；完整复制使用 `mapping.read()` 并分配 Python bytes。\n'
    checkpoint += table(['场景／代','首遍触读 ms','第二遍触读 ms','完整复制 MiB','完整复制 ms [范围]','首次 COW ms','首遍 minor/major'],[
        [key,fmt(g,'refault_ms',digits=3),fmt(g,'warm_touch_ms',digits=3),fmt(g,'full_copy_bytes',MIB),fmt(g,'full_copy_ms',spread=True),
         fmt(g,'first_cow_ms',digits=3),fmt(g,'guest_minor_faults',digits=0)+'/'+fmt(g,'guest_major_faults',digits=0)]
        for key,g in data['checkpoint_groups'].items()])
    checkpoint += '原因与优化方向见[瓶颈分析](../history/20261109/BOTTLENECKS.md)。\n'
    checkpoint += '## 持续／突发工作集的恢复成本\n\n四文件共 256 MiB；暂停＋收尾＋首遍在每轮内求和，再汇总中位数。\n'
    checkpoint += table(['场景／代','运行期登记累计 ms','登记 guest CPU ms','登记收尾 ms','首遍触读 ms [范围]',
                         '第二遍 ms','暂停＋收尾＋首遍 ms','首遍 guest minor/major'],[
        [key,fmt(g,'runtime_stage_elapsed_ms'),fmt(g,'runtime_stage_cpu_ms'),fmt(g,'trajectory_runtime_stage_drain_ms'),
         fmt(g,'trajectory_first_touch_ms',spread=True),fmt(g,'trajectory_second_touch_ms'),
         fmt(g,'trajectory_pause_with_stage_drain_plus_first_ms'),
         fmt(g,'trajectory_first_touch_minor_faults',digits=0)+'/'+fmt(g,'trajectory_first_touch_major_faults',digits=0)]
        for key,g in data['checkpoint_groups'].items() if '/sustained/' in key or '/burst/' in key])
    for name,content in [('READ_WRITE.md',io),('MEMORY.md',memory),('CHECKPOINT.md',checkpoint)]:
        (output/name).write_text(content.rstrip()+'\n')
    # Flat per-round exports keep all quantiles, counters and phase values reviewable.
    for name in ('write','io','checkpoint','memory','preparation'):
        samples = data['samples'] if name=='write' else data[name+'_samples']
        rows = [dict({k:v for k,v in r.items() if k != 'values'}, **r['values']) for r in samples]
        if rows:
            keys = sorted(set().union(*(r.keys() for r in rows)))
            with (output/(name+'-samples.csv')).open('w') as stream:
                writer = csv.DictWriter(stream, fieldnames=keys)
                writer.writeheader(); writer.writerows(rows)
    print('Rendered supplemented tables and per-round CSV files')
