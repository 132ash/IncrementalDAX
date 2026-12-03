"""Bounded scheduler evidence for separate tool diagnostics."""
from pathlib import Path


def functions(enabled):
    tracing=Path('/sys/kernel/debug/tracing')
    instance=tracing/'instances/idax-functions'
    if enabled:
        available={line.split()[0] for line in (tracing/'available_filter_functions').read_text().splitlines()}
        roots=('idax_catalog_activate','idax_catalog_read','idax_cache_read','idax_cache_fault',
               'idax_cache_cow','read_window_get','native_read_prepare',
               'idax_cache_invalidate','idax_catalog_dirty','truncate_inode_pages_range',
               'synchronize_rcu','synchronize_srcu','filemap_invalidate_lock',
               'native_window_release','window_request',
               'ext4_sync_file','file_write_and_wait_range','jbd2_log_wait_commit',
               'blkdev_issue_flush','submit_bio_wait',
               'ext4_file_read_iter','do_munmap','exit_mmap','mprotect_fixup',
               'do_anonymous_page','wp_page_copy','handle_mm_fault','do_user_addr_fault',
               '__alloc_pages','__folio_alloc','filemap_fault','page_reporting_process')
        selected=sorted(n for n in available if any(n==r or n.startswith(r+'.') for r in roots))
        instance.mkdir()
        (instance/'tracing_on').write_text('0')
        (instance/'buffer_size_kb').write_text('8192')
        (instance/'set_ftrace_filter').write_text('\n'.join(selected))
        (instance/'current_tracer').write_text('function_graph')
        (instance/'options/funcgraph-tail').write_text('1')
        (instance/'options/funcgraph-proc').write_text('1')
        (instance/'tracing_on').write_text('1')
        return dict(functions=selected)
    (instance/'tracing_on').write_text('0')
    result=dict(trace=(instance/'trace').read_text(),
                cpu_stats={p.parent.name:p.read_text() for p in (instance/'per_cpu').glob('cpu*/stats')})
    instance.rmdir()
    return result


def schedule(enabled):
    instance=Path('/sys/kernel/debug/tracing/instances/idax-schedule')
    if enabled:
        instance.mkdir()
        try:
            (instance/'tracing_on').write_text('0')
            (instance/'buffer_size_kb').write_text('1024')
            events=['sched/sched_switch','sched/sched_process_fork',
                    'sched/sched_process_exec','sched/sched_process_exit']
            events.extend('syscalls/sys_'+edge+'_'+name
                          for name in ('clock_nanosleep','wait4','poll','ppoll','pselect6')
                          for edge in ('enter','exit'))
            selected=[]
            for name in events:
                path=instance/'events'/name/'enable'
                if path.exists():path.write_text('1');selected.append(name)
            (instance/'tracing_on').write_text('1')
            return dict(events=selected)
        except BaseException:
            (instance/'tracing_on').write_text('0')
            instance.rmdir()
            raise
    (instance/'tracing_on').write_text('0')
    result=dict(trace=(instance/'trace').read_text(),
                cpu_stats={p.parent.name:p.read_text() for p in (instance/'per_cpu').glob('cpu*/stats')})
    instance.rmdir()
    return result
