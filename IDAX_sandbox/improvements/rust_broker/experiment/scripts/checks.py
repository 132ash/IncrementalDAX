#!/usr/bin/env python3
"""Build provenance, patch idempotence and a temporary-index publication gate."""
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from analyze import load, direct, B1

ROOT=Path(__file__).resolve().parents[4]
REPO=ROOT.parent
EXPERIMENT=ROOT/'improvements/rust_broker/experiment'


def digest(path):return hashlib.sha256(path.read_bytes()).hexdigest()


def run(args,**kwargs):
    return subprocess.run(args,cwd=REPO,text=True,capture_output=True,check=True,**kwargs).stdout


def generated():
    paths=[]
    for last,prefix in [(ROOT/'build/agentenv-integration-last',ROOT/'vendor/agentenv'),
                        (ROOT/'build/storage-integration-last',ROOT/'vendor/agentenv/storage/overlaybd/src')]:
        paths.extend(prefix/p.relative_to(last) for p in last.rglob('*') if p.is_file())
    for source in (ROOT/'src/agentenv').glob('*.rs'):
        paths.append(ROOT/'vendor/agentenv/src/sandbox/firecracker'/source.name)
    paths.extend([ROOT/'vendor/agentenv/storage/overlaybd/src/image/materialize.rs',
        ROOT/'vendor/agentenv/storage/overlaybd/src/lsmt/shared_compact.rs',ROOT/'build/native-support/native.rs',
        ROOT/'patches/agentenv.patch',ROOT/'patches/storage.patch'])
    return {str(p.relative_to(ROOT)):digest(p) for p in sorted(set(paths))}


def main():
    before=generated()
    for _ in range(2):
        run(['python3',str(ROOT/'scripts/apply-storage.py')]);run(['python3',str(ROOT/'scripts/apply-agentenv.py')])
        assert generated()==before,'generated source or patch is not byte-idempotent'
    tests=(ROOT/'build/rust-broker-local-final.log').read_text()
    matched=re.search(r'test result: ok\. (\d+) passed; 0 failed',tests)
    assert matched,tests[-2000:]
    run(['python3',str(ROOT/'tests/fork_compact.py')])
    source_identity=json.loads(run(['python3',str(ROOT/'tests/source_identity.py')]))
    assert source_identity['passed'] and source_identity['cross_filesystem']=='EXDEV'
    original=subprocess.check_output(['git','show','HEAD:IDAX_sandbox/scripts/broker.py'],cwd=REPO)
    assert original==(ROOT/'scripts/broker.py').read_bytes(),'Python A/B baseline changed'
    actual_index=json.loads(run(['python3',str(REPO/'idaxfs/scripts/check_git_contents.py'),'--index']))
    assert actual_index['violations']==0
    index_path=Path(run(['git','rev-parse','--git-path','index']).strip())
    if not index_path.is_absolute():index_path=REPO/index_path
    index_hash=digest(index_path)
    with tempfile.TemporaryDirectory(prefix='idax-publish-',dir=ROOT/'build') as temporary:
        temporary_index=Path(temporary)/'index';shutil.copy2(index_path,temporary_index)
        environment=dict(os.environ,GIT_INDEX_FILE=str(temporary_index))
        run(['git','add','--','IDAX_sandbox'],env=environment)
        proposed=json.loads(run(['python3',str(REPO/'idaxfs/scripts/check_git_contents.py'),'--index'],env=environment))
        assert proposed['violations']==0
        paths=run(['git','diff','--cached','--name-only','--','IDAX_sandbox'],env=environment).splitlines()
        assert all((REPO/p).stat().st_size<1<<20 for p in paths if (REPO/p).is_file())
    assert digest(index_path)==index_hash,'user index changed'
    binaries={name:dict(bytes=(ROOT/name).stat().st_size,sha256=digest(ROOT/name)) for name in [
        'build/cargo/release/server','build/cargo/release/idax-native','build/cargo/release/aenv',
        'build/firecracker-target/x86_64-unknown-linux-musl/release/firecracker','build/tools.ext4',
        'build/kernel-host/arch/x86/boot/bzImage']}
    hosts=[json.loads(p.read_text()) for p in (EXPERIMENT/'results').glob('*/benchmark-host.json')]
    assert all(r.get('restored') for r in hosts),'benchmark host not restored'
    reference=hosts[0]
    current_policies={p:{key:(Path(p)/key).read_text().strip() for key in saved} for p,saved in reference['policies'].items()}
    current_ksm=Path('/sys/kernel/mm/ksm/run').read_text().strip()
    assert current_policies==reference['policies'] and current_ksm==reference['ksm_before'],'current host settings differ from the original state'
    owned_vms=[]
    for proc in Path('/proc').glob('[0-9]*/cmdline'):
        try:
            args=proc.read_bytes().split(b'\0')
            if args and Path(os.fsdecode(args[0])).name.startswith('qemu-system-') and any(b'/IDAX_sandbox/runtime/lab-' in arg for arg in args):
                owned_vms.append(int(proc.parent.name))
        except (OSError,ValueError):pass
    assert not owned_vms,owned_vms
    lifecycle=[];body_observations=0
    for cell,phase in [(c,'p4') for c in (*B1,'b3-generations','b3-selective','combined-compact-final','separate-compact')]+[('p2-final','p2'),('p3-final','p3')]:
        data=load(cell,phase);assert data and data['passed'],cell
        for row in data.get('runs',[data]):
            cleanup=row['cleanup']
            assert 'new_native_server_fds' in cleanup and not any(cleanup.values()),(cell,cleanup)
            if row.get('observations'):
                assert direct(row),(cell,'O_DIRECT')
                body_observations+=len(row['observations'])
            lifecycle.append(dict(cell=cell,round=row.get('round'),case=row.get('case',row.get('variant')),
                new_native_server_fds=0,new_processes=0,new_devices=0))
    for cell,phase in [('p2-final','p2'),('p3-audit','p3'),('combined-compact-audit','p4'),('separate-compact-audit','p4')]:
        data=load(cell,phase);assert data and data['passed'],cell
        assert data['broker_audits'],cell
        for audit in data['broker_audits']:
            assert not audit['python_brokers'] and audit['body_io_fds'] and all(f['direct'] for f in audit['body_io_fds']),cell
            body_observations+=1
    report=dict(passed=True,local_rust_tests=int(matched[1]),fork_compact_tests=6,source_identity=source_identity,
        apply_idempotence=dict(passed=True,consecutive_reapplications=2,generated_files=before),
        python_broker_unchanged=True,python_broker_sha256=digest(ROOT/'scripts/broker.py'),
        actual_index_check=actual_index,proposed_index_check=proposed,user_index_unchanged=True,
        proposed_sandbox_files=len(paths),all_proposed_files_strictly_below_1_mib=True,
        binaries=binaries,tools_version=(ROOT/'config/tools-version').read_text().strip(),
        benchmark_host_restored=True,native_server_fds_zero=True,lifecycle_audits=lifecycle,
        current_host_state=dict(matches_original=True,ksm=current_ksm,policies=current_policies,owned_lab_vms=owned_vms),
        body_direct_io_observations=body_observations,body_direct_io_all_observations=True,
        outside_scope_note='idaxfs and baseline worktrees were inputs; pre-existing baseline submodule changes were preserved.')
    (EXPERIMENT/'checks-final.json').write_text(json.dumps(report,indent=2)+'\n')
    print(json.dumps({k:v for k,v in report.items() if k not in ('apply_idempotence','binaries')},indent=2))


if __name__=='__main__':main()
