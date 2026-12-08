#!/usr/bin/env python3
"""Summarize independent window/fault traces; no performance acceptance gates."""
import argparse
from bisect import bisect_right, insort
from collections import Counter, defaultdict
import json
from pathlib import Path
import re
import statistics


def distribution(values):
    values=sorted(values)
    return dict(count=len(values),total_ms=sum(values)/1e6,
        mean_us=statistics.mean(values)/1e3 if values else 0,
        p50_us=statistics.median(values)/1e3 if values else 0,
        p95_us=values[min(len(values)-1,int(len(values)*.95))]/1e3 if values else 0)


def stacks(path):
    counts=Counter();total=0;lock=0
    for block in path.read_text().split('\n\n'):
        lines=block.splitlines()
        if not lines:continue
        m=re.search(r':\s+(\d+) cycles:H:',lines[0])
        if not m:continue
        period=int(m[1]);total+=period
        if len(lines)>1 and 'queued_spin_lock_slowpath' in lines[1]:
            names=tuple(re.sub(r'^\s*[0-9a-f]+\s+','',x).split('+')[0] for x in lines[1:])
            counts[names]+=period;lock+=period
    return dict(total_period=total,lock_pct=lock/total*100 if total else 0,
        top_stacks=[dict(stack=k,period=v,lock_pct=v/lock*100) for k,v in counts.most_common(10)])


def analyze(directory,system):
    label=f'agent-replay-1-{system}'
    d=json.loads((directory/(label+'.json')).read_text())
    if d['strategy']!='grpo':
        raise ValueError('fault classification requires independent GRPO VMs; restored alias state is not in MMIO logs')
    metadata=json.loads((directory/(label+'-window-profile.json')).read_text())
    actual_spte=metadata.get('actual_spte',False)
    first=min(a['start_ns'] for a in d['actions']);last=max(a['end_ns'] for a in d['actions'])
    windows=[];records=[]
    for path in directory.glob(label+'-vm-*-prefault.log'):
        for line in path.read_text().splitlines():
            m=re.search(r'IDAX_(SOURCE|WINDOW) (\{.*\})',line)
            if not m:continue
            row=json.loads(m[2]);kind=m[1]
            effective=row['start_ns']+(row['ns'] if kind=='WINDOW' and row['op']==2 else 0)
            records.append((effective,kind,row))
            if kind=='WINDOW':windows.append(row)
    if d['system']=='native' and not records:
        raise ValueError('source classification requires prefault_profile=true and preserved QEMU logs')
    records.sort(key=lambda r:r[0]);cursor=0
    bindings=defaultdict(dict);aliases=defaultdict(dict);alias_starts=defaultdict(list)
    seen_source=set();seen_gfn=set()
    pending={};since=defaultdict(list);last_exit={};summary=defaultdict(Counter)
    unmapped=set();mapped_spans=set();high=defaultdict(int)
    pf_times=defaultdict(list);zap_times=[];tlb_times=[];faults=[];source_slots=defaultdict(Counter)
    event_re=re.compile(r'\s*.+?\s+(\d+)/(\d+)\s+(\d+)\.(\d+):\s+(\S+):\s*(.*)')
    fields_re=re.compile(r'(gpa|result|bytes)=(-?0x[\da-f]+|-?\d+)')
    def coordinates(pid,gfn):
        starts=alias_starts[pid];at=bisect_right(starts,gfn)-1
        if at>=0:
            a=aliases[pid][starts[at]]
            start=(a['base']+a['offset'])//4096
            if start<=gfn<start+a['length']//4096:
                return 'compact',(pid,a['index'],a['generation'],a['source']//4096+gfn-start)
        for b in bindings[pid].values():
            start=(b['base']+b['offset'])//4096
            if start<=gfn<start+b['length']//4096:
                return 'original',(pid,b['index'],b['generation'],b['offset']//4096+gfn-start)
        return 'ram_or_other',None
    event_counts=Counter();lost=[]
    for line in (directory/(label+'-window-profile/events.txt')).open():
        if 'LOST' in line:lost.append(line.strip())
        m=event_re.match(line)
        if not m:continue
        pid,tid=int(m[1]),int(m[2]);now=int(m[3])*10**9+int(m[4].ljust(9,'0'));event,payload=m.group(5,6)
        while cursor<len(records) and records[cursor][0]<=now:
            _,kind,row=records[cursor];cursor+=1
            if kind=='SOURCE':bindings[row['pid']][row['index']]=row
            elif not row['error']:
                begin=(row['base']+row['offset'])//4096;owner=row['pid']
                if metadata.get('clock')=='CLOCK_MONOTONIC' and metadata.get('mmio_exit_49') and row['tid'] in last_exit:
                    row['queue_ns']=row['start_ns']-last_exit[row['tid']]
                if row['op']==1:
                    key=(owner,row['index'],row['generation'],row['source'],row['length'])
                    row['source_span_remap']=key in mapped_spans
                    row['slot_reuse']=row['offset']<high[owner]
                    high[owner]=max(high[owner],row['offset']+row['length'])
                    mapped_spans.add(key)
                    if begin not in aliases[owner]:insort(alias_starts[owner],begin)
                    aliases[owner][begin]=row
                elif row['op']==2 and begin in aliases[owner]:
                    del aliases[owner][begin];alias_starts[owner].remove(begin)
        if first<=now<=last:event_counts[event]+=1
        fields={k:int(v,0) for k,v in fields_re.findall(payload)}
        if event=='kvm:kvm_exit':last_exit[tid]=now
        elif event=='idax_r3:pf':
            gfn=fields['gpa']//4096;kind,key=coordinates(pid,gfn)
            pending[tid]=dict(time=now,gfn=gfn,kind=kind,key=key,
                repeated_source=key in seen_source if key else False,
                repeated_gfn=(pid,gfn) in seen_gfn,invalidated=(pid,gfn) in unmapped,
                requests=0,prepared=0,mapped=0)
        elif event=='kvmmmu:kvm_mmu_spte_requested':
            spte=re.search(r'gfn ([0-9a-f]+) pfn ([0-9a-f]+) level (\d+)',payload)
            if not spte or int(spte[2],16)>=1<<52:continue
            gfn=int(spte[1],16);kind,key=coordinates(pid,gfn)
            if key and not actual_spte:seen_source.add(key);seen_gfn.add((pid,gfn))
            if tid in pending:pending[tid]['requests']+=1
        elif event=='kvmmmu:kvm_tdp_mmu_spte_changed':
            spte=re.search(r'gfn ([0-9a-f]+) level (\d+) old_spte ([0-9a-f]+) new_spte ([0-9a-f]+)',payload)
            if not spte:continue
            gfn,level,old,new=int(spte[1],16),int(spte[2]),int(spte[3],16),int(spte[4],16)
            old_present=bool(old&7) and (level==1 or bool(old&128))
            new_present=bool(new&7) and (level==1 or bool(new&128))
            if not old_present and not new_present:continue
            pages=1<<(9*(level-1))
            if new_present and not old_present and tid in pending:pending[tid]['mapped']+=pages
            kind,key=coordinates(pid,gfn)
            if key:
                for n in range(pages):
                    page=(pid,gfn+n)
                    if old_present and not new_present:unmapped.add(page)
                    if new_present:
                        seen_gfn.add(page);seen_source.add((*key[:-1],key[-1]+n));unmapped.discard(page)
        elif event=='idax_r3:pf_done':
            row=pending.pop(tid,None)
            if row and fields.get('result')==5 and first<=row['time']<=last:
                kind=row['kind'];summary[kind]['pf_fixed']+=1
                summary[kind]['repeated_source']+=row['repeated_source']
                summary[kind]['repeated_gfn']+=row['repeated_gfn']
                summary[kind]['spte_requests']+=row['requests']
                summary[kind]['prepared_pages']+=row['prepared']
                summary[kind]['actual_new_mapped_pages']+=row['mapped']
                summary[kind]['after_invalidation']+=row['invalidated']
                summary[kind]['no_neighbor']+=row['prepared']==0
                if row['key']:source_slots[kind][row['key'][1]]+=1
                pf_times[kind].append(now-row['time'])
                if row['key'] and len(faults)<64:faults.append(row)
        elif event=='idax_r3:prepare_done' and tid in pending:
            pending[tid]['prepared']+=max(0,fields.get('bytes',0))//4096
        elif event in ('idax_r3:zap','idax_r3:tlb','idax_r3:tlb_range'):
            since[(tid,event)].append(now)
        elif event in ('idax_r3:zap_done','idax_r3:tlb_done','idax_r3:tlb_range_done'):
            name=event.removesuffix('_done');values=since[(tid,name)]
            if values:
                start=values.pop()
                if first<=start<=last:
                    (zap_times if name.endswith('zap') else tlb_times).append((tid,start,now))
    selected=[w for w in windows if first<=w['start_ns']<=last]
    window_result={}
    for op,name in [(1,'map'),(2,'unmap'),(3,'read_prepare')]:
        rows=[w for w in selected if w['op']==op]
        window_result[name]=dict(duration=distribution([w['ns'] for w in rows]),
            queue=distribution([w['queue_ns'] for w in rows if 'queue_ns' in w]),
            readahead_ms=sum(w['readahead_ns'] for w in rows)/1e6,
            prefault_ms=sum(w['prefault_ns'] for w in rows)/1e6,
            small_4k=sum(w['length']==4096 for w in rows),
            bytes=sum(w['length'] for w in rows),major=sum(w['major'] for w in rows),
            inblock=sum(w['inblock'] for w in rows),errors=sum(w['error']!=0 for w in rows),
            source_span_remaps=sum(w.get('source_span_remap',False) for w in rows),
            slot_reuses=sum(w.get('slot_reuse',False) for w in rows))
    for kind,row in summary.items():
        row['prepared_progress_pages_per_fixed']=1+row['prepared_pages']/row['pf_fixed']
        row['actual_new_pages_per_fixed']=row['actual_new_mapped_pages']/row['pf_fixed'] if actual_spte else None
    return dict(scope='first tool start through last tool end; history includes VM startup',
        actual_spte=actual_spte,
        note='original coordinates serve short reads and wide mmap; SPTE requests and prefault progress are not unique EPT installs',
        tool_interval_ns=[first,last],windows=window_result,faults=dict(summary),
        fault_duration={k:distribution(v) for k,v in pf_times.items()},
        zap=distribution([end-start for _,start,end in zap_times]),
        tlb=distribution([end-start for _,start,end in tlb_times]),
        events=dict(event_counts),lost=lost,source_slots=dict(source_slots),first_faults=faults)


def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('directory',type=Path);args=p.parse_args()
    result={}
    for system in ['previous','native','overlaybd']:
        if not (args.directory/f'agent-replay-1-{system}.json').exists():continue
        result[system]=analyze(args.directory,system)
        path=args.directory/f'agent-replay-1-{system}-host-perf/stacks.txt'
        if path.exists():result[system]['locks']=stacks(path)
    path=args.directory.parent/'window-summary.json';path.write_text(json.dumps(result,indent=2)+'\n')
    print(path)


if __name__=='__main__':main()
