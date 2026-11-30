"""Private tracefs instance, filtered to this VM's source aperture and vCPUs."""
import json
import os
from pathlib import Path
import re
import subprocess


def run(*args, **kwargs):
    return subprocess.run(list(map(str,args)),check=True,**kwargs)


class Trace:
    def __init__(self, guest, geometry, output, label, buffer_kb=131072):
        self.path=Path('/sys/kernel/debug/tracing/instances')/f'idax-map-{guest.vm.process.pid}'
        self.output,self.label=output,label
        run('sudo','-n','mkdir',self.path)
        def write(path,value,append=False):
            run('sudo','-n','tee',*(['-a'] if append else []),self.path/path,input=str(value)+'\n',text=True,stdout=subprocess.DEVNULL)
        self.write=write
        try:
            write('trace_clock','mono')
            tids=[r['thread-id'] for r in guest.vm.qmp.execute('query-cpus-fast')]
            cpus=set().union(*(os.sched_getaffinity(tid) for tid in tids))
            self.cpus=cpus
            mask=sum(1<<cpu for cpu in cpus)
            write('tracing_cpumask',format(mask,'x'))
            write('buffer_size_kb',buffer_kb)
            write('set_ftrace_filter','get_user_pages_unlocked pin_user_pages_fast pin_user_pages_unlocked')
            write('set_ftrace_pid',' '.join(map(str,tids)))
            write('current_tracer','function')
            target='('+' || '.join(f'common_pid == {tid}' for tid in tids)+')'
            gpa,end=geometry['gpa'],geometry['gpa']+geometry['length']
            for event,condition in [
                ('kvm/kvm_page_fault',f'fault_address >= {gpa} && fault_address < {end}'),
                ('kvmmmu/kvm_mmu_set_spte',f'gfn >= {gpa//4096} && gfn < {end//4096}'),
                ('huge_memory/mm_khugepaged_collapse_file','')]:
                if not (self.path/'events'/event).exists(): continue
                write('events/'+event+'/filter',target+(' && '+condition if condition else ''))
                write('events/'+event+'/enable',1)
            self.exit_trigger='hist:keys=exit_reason:sort=hitcount if '+target
            write('events/kvm/kvm_exit/trigger',self.exit_trigger)
            self.graph=os.environ.get('IDAX_SPARSE_FAULT_GRAPH') == '1'
            if self.graph:
                write('set_ftrace_filter','filemap_fault')
                # The instance's function filter limits graph entries to
                # filemap_fault; graph root/depth controls are global only.
                write('current_tracer','function_graph')
                write('options/funcgraph-abstime',1)
            write('tracing_on',1)
        except BaseException:
            run('sudo','-n','rmdir',self.path)
            raise

    def close(self):
        try:
            self.write('tracing_on',0)
            self.write('events/kvm/kvm_exit/trigger',self.exit_trigger.replace(' if ',':pause if '),append=True)
            trace=run('sudo','-n','cat',self.path/'trace',capture_output=True,text=True).stdout
            (self.output/(self.label+'.trace')).write_text(trace)
            counts={}
            for level in re.findall(r'kvm_mmu_set_spte:.* level (\d+)',trace):
                counts[level]=counts.get(level,0)+1
            coverage={}
            for gfn,level in re.findall(r'kvm_mmu_set_spte: gfn ([0-9a-f]+).* level (\d+)',trace):
                gfn,level=int(gfn,16),int(level)
                pages=1 << (9*(level-1))
                base=gfn//pages*pages
                for page in range(base,base+pages): coverage[page]=max(level,coverage.get(page,0))
            huge=sum(v>=2 for v in coverage.values())*4096
            migrations=re.findall(r'mm_khugepaged_collapse_file:.*nr=(\d+), result=(\w+)',trace)
            histogram=run('sudo','-n','cat',self.path/'events/kvm/kvm_exit/hist',capture_output=True,text=True).stdout
            (self.output/(self.label+'-exits.txt')).write_text(histogram)
            names={1:'EXTERNAL_INTERRUPT',12:'HLT',31:'MSR_READ',32:'MSR_WRITE',45:'EOI_INDUCED',
                48:'EPT_VIOLATION',49:'EPT_MISCONFIG',52:'PREEMPTION_TIMER'}
            exits={names.get(int(reason),reason):int(count) for reason,count in
                re.findall(r'exit_reason:\s*(\d+).*hitcount:\s*(\d+)',histogram)}
            written=re.search(r'entries-in-buffer/entries-written: (\d+)/(\d+)',trace)
            buffer_stats=run('sudo','-n','cat',*[self.path/f'per_cpu/cpu{cpu}/stats' for cpu in sorted(self.cpus)],capture_output=True,text=True).stdout
            (self.output/(self.label+'-buffers.txt')).write_text(buffer_stats)
            overruns=sum(int(n) for n in re.findall(r'^(?:overrun|commit overrun):\s*(\d+)',buffer_stats,re.M))
            result=dict(trace_mode='filemap_fault_graph' if self.graph else 'gup_functions',
                vcpu_gup_calls=None if self.graph else sum(trace.count(name+' <-') for name in ('get_user_pages_unlocked','pin_user_pages_fast','pin_user_pages_unlocked')),source_ept_faults=trace.count('kvm_page_fault:'),source_spte=counts,
                vm_exits=sum(exits.values()),exit_reasons=exits,
                source_ept_bytes=len(coverage)*4096,source_ept_huge_bytes=huge,
                file_collapse_results=migrations,overrun=bool(overruns or (written and written[1]!=written[2])))
            (self.output/(self.label+'.json')).write_text(json.dumps(result,indent=2)+'\n')
            if result['overrun']: raise RuntimeError('source trace buffer overrun')
            if not result['vm_exits']: raise RuntimeError('empty VM exit histogram')
            return result
        finally:
            run('sudo','-n','rmdir',self.path)
