"""Execute frozen task actions inside the measured full task filesystem."""
import base64
import ctypes
import json
import os
from pathlib import Path
import resource
import signal
import stat
import subprocess
import time

# Load measurement helpers before checkpoint unmounts the host share.
import agent_cache
import agent_io

STATE = {}


def cache_census(root):
    """Post-run inode-cache census, without reading file contents or faulting maps.

    Directory traversal and inode opens can change metadata caches. This must
    run after the primary measurements. nrpages counts ordinary cache; native
    shared entries are reported separately and are not host resident bytes.
    """
    from native_e2_guest import status, ranges, dump_ranges
    from demand_catalog_guest import identity
    started = time.perf_counter_ns()
    before = Path('/proc/meminfo').read_text()
    rows, errors, seen = [], [], set()
    counts = {}
    for scope, base in [('task', root), ('rootfs', Path('/'))]:
        device = base.stat().st_dev
        scanned = 0
        for directory, dirs, files in os.walk(base, followlinks=False):
            keep = []
            for name in dirs:
                path = Path(directory)/name
                try:
                    st = path.lstat()
                    if stat.S_ISDIR(st.st_mode) and st.st_dev == device:
                        keep.append(name)
                except FileNotFoundError:
                    pass
            dirs[:] = keep
            for name in files:
                path = Path(directory)/name
                try:
                    st = path.lstat()
                    if not stat.S_ISREG(st.st_mode) or st.st_dev != device:
                        continue
                    key = (st.st_dev, st.st_ino)
                    if key in seen:
                        continue
                    seen.add(key)
                    scanned += 1
                    value = status(path)
                    if not (value['private_pages'] or value['shared_pages']):
                        continue
                    row = dict(scope=scope, file=str(path.relative_to(base)),
                               **identity(path), **value)
                    row['ordinary_ranges'] = [dict(logical=r['logical'], length=r['length'])
                                               for r in dump_ranges(path, 1)]
                    row['range_stats'] = ranges(path)
                    row['ordinary_ranges_bytes'] = sum(r['length'] for r in row['ordinary_ranges'])
                    rows.append(row)
                except FileNotFoundError:
                    continue
                except OSError as error:
                    errors.append(dict(scope=scope, file=str(path), error=str(error)))
        counts[scope] = scanned
    return dict(files=rows, scanned=counts, errors=errors,
                meminfo_before=before, meminfo_after=Path('/proc/meminfo').read_text(),
                elapsed_ns=time.perf_counter_ns()-started, body_read_bytes=0,
                scope='Linked regular files on task and guest root devices; hardlinks deduplicated; metadata observation perturbs caches')


def candidates(root):
    started = time.perf_counter_ns()
    device = root.stat().st_dev
    names, sizes = [], []
    file_count = file_bytes = 0
    for directory, dirs, files in os.walk(root, followlinks=False):
        dirs[:] = [name for name in dirs if not (Path(directory)/name).is_symlink()
                   and (Path(directory)/name).stat().st_dev == device]
        for name in files:
            path = Path(directory)/name
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_dev != device:
                continue
            file_count += 1
            file_bytes += info.st_size
            if info.st_size >= 128 << 10:
                names.append(str(path.relative_to(root)))
                sizes.append(info.st_size)
    return dict(files=names, candidate_sizes=sizes, candidate_bytes=sum(sizes),
                file_count=file_count, file_bytes=file_bytes, discovery_ns=time.perf_counter_ns()-started)


def repository_state(root):
    result = {}
    repo = root/'testbed'
    for directory, dirs, files in os.walk(repo,followlinks=False):
        dirs[:] = [name for name in dirs if name not in
                   ('.git','node_modules','__pycache__','.pytest_cache','.hypothesis')]
        for name in files:
            path = Path(directory)/name
            st = path.lstat()
            result[str(path.relative_to(repo))] = (st.st_mode,st.st_size,st.st_mtime_ns//1_000_000_000)
    return result


def command(root, request, native):
    op = request['operation'][6:]
    if op == 'page-cache':
        from agent_cache import census
        return census()
    if op == 'cache-census':
        if not native:
            raise ValueError('cache census requires the native status/dump ioctls')
        return cache_census(root)
    if op == 'counters':
        from native_mapping_guest import counters
        from native_e2_guest import memmap, profile
        return dict(device=counters() if native else {},memmap=memmap() if native else {},
                    write_profile=profile() if native and STATE.get('diagnostic') else {},meminfo=Path('/proc/meminfo').read_text(),vmstat=Path('/proc/vmstat').read_text())
    if op == 'setup':
        STATE['diagnostic'] = request.get('diagnostic',False)
        STATE['baseline'] = request.get('baseline') or repository_state(root)
        STATE['env'] = dict(item.split('=',1) for item in request['env'] if '=' in item)
        STATE['env'].setdefault('HOME','/root')
        STATE['env'].setdefault('USER','root')
        STATE['env'].setdefault('LOGNAME','root')
        # These paths had their image's root-disk semantics during sampling.
        # Mount only kernel interfaces and the original shm tmpfs separately.
        mounts=[]
        for name in ('sys','dev'):
            target = root/name
            target.mkdir(exist_ok=True)
            if name=='sys':
                subprocess.run(['mount','-t','sysfs','-o','ro','sysfs',str(target)],check=True)
            else:
                subprocess.run(['mount','--rbind','/'+name,str(target)],check=True)
                subprocess.run(['mount','--make-rslave',str(target)],check=True)
            mounts.append(str(target))
        # Match the sampled Docker container's persistent PID namespace and
        # its PID 1 sleep process. /proc then exposes only task processes.
        container=subprocess.Popen(['unshare','--pid','--fork','chroot',str(root),'/bin/sleep','infinity'],
            env=STATE['env'],stdout=subprocess.DEVNULL,stderr=subprocess.PIPE)
        deadline=time.monotonic()+10
        while True:
            children=Path(f'/proc/{container.pid}/task/{container.pid}/children').read_text().split()
            if children:
                target=int(children[0])
                try:
                    if Path(f'/proc/{target}/comm').read_text().strip()=='sleep': break
                except FileNotFoundError:
                    pass
            if container.poll() is not None or time.monotonic()>deadline:
                raise RuntimeError('task PID namespace setup: '+container.stderr.read().decode())
            time.sleep(.01)
        subprocess.run(['nsenter','--target',str(target),'--pid','mount','-t','proc','proc',str(root/'proc')],check=True)
        mounts.append(str(root/'proc'))
        STATE['container']=container
        STATE['container_pid']=target
        STATE['mounts'] = mounts
        return dict(mounts=mounts, baseline=STATE['baseline'], task_device=root.stat().st_dev,
            tmp_device=(root/'tmp').stat().st_dev, executable_paths=['/testbed','/opt','/usr','/bin'],
            candidates=candidates(root) if request.get('discover',True) else dict(files=[],candidate_bytes=0,discovery_ns=0), strace_available=Path('/usr/bin/strace').exists())
    if op == 'discover':
        return candidates(root)
    if op == 'action':
        env = STATE['env'].copy()
        # The sampled image environment, not the controller's Python PATH,
        # decides which interpreter and dependency environment is selected.
        args = ['nsenter','--target',str(STATE['container_pid']),'--pid',
                'chroot',str(root),'/bin/bash','-o','pipefail','-c',request['command']]
        trace = Path('/run/idax-agent.trace')
        io_trace = request.get('io_trace', False)
        if io_trace:
            from agent_io import block_counters
            io_before = block_counters(root)
            args = ['strace','-f','-qq','-ttt','-T','-yy','-s','0','-o',str(trace),
                    '-e','trace=read,pread64,readv,preadv,preadv2,write,pwrite64,writev,pwritev,pwritev2,fsync,fdatasync',*args]
        elif request.get('diagnostic'):
            args = ['strace','-f','-qq','-ttt','-T','-yy','-s','256','-o',str(trace),
                    '-e','trace=%file,%desc,%process,mmap,munmap,msync',*args]
        before = resource.getrusage(resource.RUSAGE_CHILDREN)
        started = time.perf_counter_ns()
        process = subprocess.Popen(args,env=env,stdout=subprocess.PIPE,stderr=subprocess.PIPE,start_new_session=True)
        timeout = False
        try:
            stdout,stderr = process.communicate(timeout=request.get('timeout_seconds',600))
        except subprocess.TimeoutExpired:
            timeout = True
            os.killpg(process.pid, signal.SIGKILL)
            stdout,stderr = process.communicate()
        finished = time.perf_counter_ns()
        after = resource.getrusage(resource.RUSAGE_CHILDREN)
        result = dict(start_ns=started,end_ns=finished,elapsed_ns=finished-started,exit_code=process.returncode,
            timeout=timeout,stdout=stdout.decode(errors='replace'),stderr=stderr.decode(errors='replace'),
            user_ns=round((after.ru_utime-before.ru_utime)*1e9),
            system_ns=round((after.ru_stime-before.ru_stime)*1e9),
            minor_faults=after.ru_minflt-before.ru_minflt,major_faults=after.ru_majflt-before.ru_majflt,
            input_blocks=after.ru_inblock-before.ru_inblock,output_blocks=after.ru_oublock-before.ru_oublock,
            voluntary_switches=after.ru_nvcsw-before.ru_nvcsw,involuntary_switches=after.ru_nivcsw-before.ru_nivcsw,
            max_rss_kib=after.ru_maxrss)
        if io_trace:
            from agent_io import summarize, block_counters
            io_after = block_counters(root)
            result['io'] = summarize(trace.read_text(errors='replace'), root)
            result['io']['guest_block'] = {k:v-io_before[k] for k,v in io_after.items()}
        if request.get('diagnostic') or io_trace:
            result['trace'] = trace.read_text(errors='replace')
            trace.unlink()
        return result
    if op == 'files':
        repo = root/'testbed'
        before = {k:tuple(v) for k,v in request.get('baseline',STATE.get('baseline',{})).items()}
        after = repository_state(root)
        result = {}
        for name in sorted(before.keys() | after.keys()):
            if before.get(name) == after.get(name):
                continue
            path = repo/name
            if name not in after:
                result[name] = dict(deleted=True)
            elif path.is_symlink():
                result[name] = dict(symlink=os.readlink(path))
            else:
                result[name] = dict(bytes=base64.b64encode(path.read_bytes()).decode(),mode=path.stat().st_mode & 0o777)
        return result
    if op == 'verify':
        total = 0
        for name, expected in request['files'].items():
            path = root/'testbed'/name
            if expected.get('deleted'):
                assert not path.exists(), name
            elif 'symlink' in expected:
                assert path.is_symlink() and os.readlink(path) == expected['symlink'], name
            else:
                content = base64.b64decode(expected['bytes'])
                assert path.read_bytes() == content, name
                assert path.stat().st_mode & 0o777 == expected['mode'], name
                total += len(content)
        return dict(files=len(request['files']),verified_bytes=total)
    if op == 'teardown':
        os.kill(STATE['container_pid'],signal.SIGKILL)
        STATE['container'].wait(timeout=10)
        STATE['container'].stderr.close()
        for path in reversed(STATE.get('mounts',[])):
            subprocess.run(['umount','-R',path],check=True)
        STATE.clear()
        return dict(unmounted=True)
    raise ValueError(op)
