#!/usr/bin/env python3
"""Record existing test evidence, delivery limits and final owned-resource cleanup."""
from datetime import datetime
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
from zoneinfo import ZoneInfo

EXPERIMENT=Path(__file__).resolve().parents[1]
ROOT=EXPERIMENT.parents[2]
REPO=ROOT.parent
RESULTS=EXPERIMENT/'results'


def read(path):return json.loads(path.read_text())


def main():
    checks={}
    for name,log,needle in [
        ('agentenv_build','agentenv-build.log','Finished `release`'),
        ('firecracker_build','firecracker-build.log','Finished `release`'),
        ('ram_zero','ram-zero-test.log','test vstate::memory::tests::test_discarded_zero_and_untracked_reuse ... ok'),
        ('ram_image_offset','ram-offset-test.log','test vstate::memory::tests::test_dirty_memory_ranges ... ok'),
        ('reconnect_contract','reconnect-tests.log','Ran 4 tests')]:
        text=(RESULTS/log).read_text()
        checks[name]=dict(passed=needle in text and '\nerror:' not in text and '\nFAILED' not in text,
            log=str((RESULTS/log).relative_to(ROOT)))
    phases={name:read(RESULTS/name/file)['passed'] for name,file in [
        ('phase1','p4-lab.json'),('ab','p4-lab.json'),('budget-ab','p4-lab.json'),
        ('regression','p3-lab.json'),('phase3','p4-lab.json')]}
    p4=read(RESULTS/'phase3/p4-lab.json')
    assert all(r['actions']==104 and r['body_direct_io_verified'] for r in p4['runs'])
    assert p4['all_branch_patches_byte_equal'] and p4['tool_exit_codes_equal'] and p4['pytest_count_vectors_equal']
    restores=[]
    for fork in read(RESULTS/'phase3/fork-stages.json')['forks']:
        if fork['mode']!='idax':continue
        for child in fork['children']:
            windows=[e for e in child['intervals'] if e['event']=='child_restore_windows']
            connects=[e for e in child['intervals'] if e['event']=='broker_vsock_connect']
            assert len(windows)==len(connects)==1
            assert connects[0]['policy']=='fast'
            assert windows[0]['budget_bytes']==128<<10 and windows[0]['prefault_bytes']<=128<<10
            restores.extend(windows)
    assert len(restores)==12
    p3=read(RESULTS/'regression/p3-lab.json')
    assert next(s for s in p3['steps'] if s.get('direct_fork'))['new_source_shared_pages']==8192
    assert all(not any(r['cleanup'].values()) for r in p4['runs']) and not any(p3['cleanup'].values())
    assert read(RESULTS/'regression/source-identity.json')['passed']
    history=json.loads(subprocess.check_output([sys.executable,str(REPO/'idaxfs/scripts/check_git_contents.py'),'--all-history'],text=True))
    spec=importlib.util.spec_from_file_location('git_contents',REPO/'idaxfs/scripts/check_git_contents.py')
    checker=importlib.util.module_from_spec(spec);spec.loader.exec_module(checker)
    new=subprocess.check_output(['git','-C',str(REPO),'ls-files','--others','--exclude-standard','-z']).decode().split('\0')
    modified=subprocess.check_output(['git','-C',str(REPO),'diff','--name-only','-z']).decode().split('\0')
    files=[name for name in set(new+modified) if name and (REPO/name).is_file()]
    violations=[dict(path=name,bytes=(REPO/name).stat().st_size,reason=checker.excluded(name)) for name in files
        if (REPO/name).stat().st_size>=1<<20 or checker.excluded(name)]
    for directory in ('scripts','tests','improvements'):
        for path in (ROOT/directory).rglob('*.py'):
            if any(part in ('runs','__pycache__') for part in path.relative_to(ROOT).parts):continue
            compile(path.read_bytes(),str(path),'exec')
    subprocess.run(['bash','-n',str(ROOT/'scripts/lab-init.sh')],check=True)
    subprocess.run(['rustfmt','--edition','2021','--check',str(ROOT/'src/firecracker/idax.rs'),str(ROOT/'src/agentenv/fork_timing.rs')],check=True)
    subprocess.run(['git','-C',str(REPO),'diff','--check'],check=True)
    # Only test-owned resources, not unrelated users' workloads.
    processes=[]
    for proc in Path('/proc').glob('[0-9]*'):
        try:
            args=(proc/'cmdline').read_bytes().split(b'\0')
            if not args or str(ROOT).encode() not in b' '.join(args):continue
            exe=Path(os.fsdecode(args[0])).name
            if exe in ('qemu-system-x86_64','server','idax-native','firecracker') or any(a.endswith(b'/scripts/broker.py') for a in args):
                processes.append(int(proc.name))
        except (OSError,ValueError):pass
    containers=subprocess.check_output(['docker','ps','--filter','name=^idax-m1-registry$','--format','{{.Names}}'],text=True).splitlines()
    mounts=[line for line in Path('/proc/self/mountinfo').read_text().splitlines() if str(ROOT) in line or '/tmp/idax-m1-shao' in line]
    host=read(RESULTS/'phase3/benchmark-host.json')
    policies_ok=all((Path(path)/key).read_text().strip()==value for path,values in host['policies'].items() for key,value in values.items())
    ksm_ok=Path('/sys/kernel/mm/ksm/run').read_text().strip()==host['ksm_before']
    restored=all(read(RESULTS/stage/'benchmark-host.json')['restored'] for stage in ('phase1','ab','budget-ab','phase3'))
    cleanup=dict(owned_processes=processes,running_owned_containers=containers,owned_mounts=mounts,
        global_ublk_devices=[str(p) for p in Path('/dev').glob('ublkb*')],
        owned_lab_directories=[str(p) for p in (ROOT/'runtime').glob('lab-*')],
        frequency_restored=policies_ok,ksm_restored=ksm_ok,all_experiment_settings_restored=restored,
        retained='Stopped local registry; builds, caches and raw evidence retained for reproduction')
    cleanup['passed']=not any(cleanup[k] for k in ('owned_processes','running_owned_containers','owned_mounts','global_ublk_devices','owned_lab_directories')) and policies_ok and ksm_ok and restored
    (RESULTS/'cleanup.json').write_text(json.dumps(cleanup,indent=2)+'\n')
    report=dict(milestone='M1.5',recorded_at=datetime.now(ZoneInfo('Asia/Shanghai')).isoformat(),checks=checks,
        phases=phases,git_history=history,delivery_files=dict(count=len(files),largest_bytes=max((REPO/n).stat().st_size for n in files),violations=violations),
        python_and_shell_syntax=True,rustfmt=True,diff_check=True,source_identity=True,
        all_branch_patches_byte_equal=True,tool_exit_codes_equal=True,pytest_count_vectors_equal=True,
        verified_fast_reconnect_and_128k_budget_children=len(restores),
        cleanup=cleanup['passed'],inherited_unchanged_checks=['M1 P0/P1/P2','native durable FLUSH/FUA'],
        passed=all(c['passed'] for c in checks.values()) and all(phases.values()) and not violations and cleanup['passed'] and history['violations']==0)
    (RESULTS/'validation.json').write_text(json.dumps(report,indent=2)+'\n')
    print(json.dumps(report,indent=2))
    assert report['passed']


if __name__=='__main__':main()
