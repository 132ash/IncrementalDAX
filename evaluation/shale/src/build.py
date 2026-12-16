"""Build just the research VMM from the two pristine, locked release trees."""
import hashlib
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import tempfile

HERE = Path(__file__).resolve().parent
PROJECT = HERE.parents[2]
SANDBOX = PROJECT / 'IDAX_sandbox'
BUILD = HERE.parent / '.artifacts/build'
FC = SANDBOX / 'vendor/firecracker'
AGENT = SANDBOX / 'vendor/agentenv-upstream'
FC_TREE = 'd069802e2d65b29b7da0e9b25411ea52c2e27ae6'
AGENT_TREE = '7988ec304ecc5c266fbb38c6ce220d60bbfdf167'
TARGET = 'x86_64-unknown-linux-musl'
KERNEL = SANDBOX / 'build/integrated/kernel/vmlinux'


def digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def assemble(dst):
    for repo, tree in [(FC, FC_TREE), (AGENT, AGENT_TREE)]:
        if subprocess.check_output(['git', '-C', repo, 'rev-parse', 'refs/idax/release'],
                                   text=True).strip() != tree:
            raise ValueError(f'Wrong release tree for {repo}')
    archive = subprocess.check_output(['git', '-C', FC, 'archive', FC_TREE])
    subprocess.run(['tar', '-xf', '-'], input=archive, cwd=dst, check=True)
    seccomp = dst / 'resources/seccomp/x86_64-unknown-linux-musl.json'
    filters = json.loads(seccomp.read_text())
    for call in ('pread64', 'pwrite64'):
        filters['vmm']['filter'].append(dict(syscall=call, comment='Aligned layered block I/O'))
    filters['vcpu']['filter'].append(dict(syscall='ioctl', comment='KVM_SET_USER_MEMORY_REGION',
        args=[dict(index=1, type='dword', op='eq', val=0x4020ae46)]))
    seccomp.write_text(json.dumps(filters, indent=4))
    src = dst / 'src/vmm/src'
    # Only the upstream LSMT mutable index, its record types and trait are
    # needed. No registry dependencies are added to Firecracker.
    index = subprocess.check_output(['git', '-C', AGENT, 'show',
                                     AGENT_TREE + ':storage/overlaybd/src/lsmt/index.rs'], text=True)
    upstream = [('use std::cmp::Ordering;', 'use std::marker::PhantomData;'),
                ('/// Represents a range', 'pub fn compress_raw_index'),
                ('pub trait LogIndex', '#[derive(Debug, Default, Clone)]\npub struct ReadOnlyIndex'),
                ('#[derive(Debug, Default)]\npub struct MutableIndex', 'pub struct ComboIndex')]
    (src / 'upper.rs').write_text('\n'.join(index[index.index(a):index.index(b)] for a, b in upstream))
    (BUILD / 'LICENSE.AgentENV').write_bytes(subprocess.check_output(
        ['git', '-C', AGENT, 'show', AGENT_TREE + ':LICENSE']))
    shutil.copy2(dst / 'LICENSE', BUILD / 'LICENSE.Firecracker')
    shutil.copy2(HERE / 'layers.rs', src / 'layers.rs')

    def edit(name, before, after, count=1):
        path = src / name
        data = path.read_text()
        if data.count(before) != count:
            raise ValueError(f'unexpected patch context in {name}')
        path.write_text(data.replace(before, after, count))

    edit('lib.rs', 'pub mod arch;', 'pub mod arch;\nmod layers;\n#[allow(dead_code)]\nmod upper;')
    # Same XSTATE compatibility fix for Linux 6.19 as the integrated VMM.
    msr = '    MSR_RANGE!(MSR_IA32_TSC_DEADLINE),'
    edit('arch/x86_64/msr.rs', msr, msr + '\n    MSR_RANGE!(0x0000_0da0),\n    MSR_RANGE!(0x0000_01c4, 2),')
    edit('devices/virtio/block/virtio/mod.rs', '\nmod io;', '\npub(crate) mod io;')
    path = 'devices/virtio/block/virtio/io/sync_io.rs'
    edit(path, '    direct: bool,\n}', '    direct: bool,\n    layers: Option<crate::layers::Block>,\n}')
    edit(path, 'SyncFileEngine { file, direct }',
         'SyncFileEngine { layers: crate::layers::Block::open(&file, direct).unwrap(), file, direct }')
    edit(path, '        self.file = file;', '        assert!(self.layers.is_none());\n        self.file = file;')
    edit(path, '        self.file\n            .seek(SeekFrom::Start(offset))',
         '''        if let Some(layers) = &mut self.layers {
            return layers.transfer(&self.file, offset, mem, addr, count, WRITE_FLAG);
        }
        self.file
            .seek(SeekFrom::Start(offset))''', count=2)
    data = (src / path).read_text().replace('WRITE_FLAG', 'false', 1).replace('WRITE_FLAG', 'true', 1)
    (src / path).write_text(data)
    edit('rpc_interface.rs', '        self.vmm.lock().expect("Poisoned lock").pause_vm()?;', r"""
        let mut vmm = self.vmm.lock().expect("Poisoned lock");
        if std::env::var_os("SHARE_INDEX").is_some() {
            // The event loop holds the VMM mutex, so device writes cannot
            // race the first dump. KVM logs new vCPU writes during the dump.
            // Use a fresh file, seeded from parent RAM for later generations.
            vmm.vm.snapshot_memory_to_file(std::path::Path::new("memory"), SnapshotType::Diff)?;
            vmm.device_manager.mark_virtio_queue_memory_dirty(vmm.vm.guest_memory());
            info!("shale: precopy_us {}", get_time_us(ClockType::Monotonic)-pause_start_us);
        }
        vmm.pause_vm()?;
        crate::layers::export_private()
            .map_err(|e| VmmActionError::NotSupported(e.to_string()))?;
""")
    pmem = 'devices/virtio/pmem/device.rs'
    line = '        let next_slot = vm.next_kvm_slot(1).ok_or(PmemError::NoKvmSlotAvailable)?;'
    edit(pmem, line, '''        if crate::layers::attach(vm, self).map_err(PmemError::BackingFile)? {
            return Ok(());
        }
''' + line)
    for op, source in [('Read', 'Some(data), None'), ('Write', 'None, Some(data)')]:
        line = f'            VcpuExit::Mmio{op}(addr, data) => {{'
        edit('vstate/vcpu.rs', line, line + f'''
                if crate::layers::mmio(addr, {source})
                    .map_err(|e| VcpuError::FaultyKvmExit(e.to_string()))? {{
                    return Ok(VcpuEmulation::Handled);
                }}''')


def main():
    BUILD.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=BUILD) as tmp:
        dst = Path(tmp)
        assemble(dst)
        command = ['cargo', 'build', '--release', '--locked', '--offline',
                   '--target', TARGET, '-p', 'firecracker', '-j', '8']
        env = dict(os.environ, CFLAGS_x86_64_unknown_linux_musl=f'-I{SANDBOX}/build/integrated/musl-include')
        subprocess.run(['bash', '-ec', 'source "$1"; export CARGO_TARGET_DIR="$2"; shift 2; exec "$@"',
                        'build', SANDBOX / 'scripts/env.sh', BUILD / 'target', *command],
                       env=env, cwd=dst, check=True)
        binary = BUILD / 'firecracker'
        shutil.copy2(BUILD / 'target' / TARGET / 'release/firecracker', binary)
        manifest = dict(kind='research-prototype', firecracker_tree=FC_TREE, agentenv_tree=AGENT_TREE,
                        kvm_host=platform.release(), command=command, sha256={
                            p.name: digest(p) for p in [binary, KERNEL, HERE / 'layers.rs', Path(__file__)]})
        (BUILD / 'manifest.json').write_text(json.dumps(manifest, indent=2) + '\n')
        print(json.dumps(manifest, indent=2))


if __name__ == '__main__':
    main()
