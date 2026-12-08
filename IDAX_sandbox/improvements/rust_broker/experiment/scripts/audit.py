"""Read-only live-process audit, outside operation timing windows."""
from pathlib import Path
import os
from observe import backing_files

ROOT=Path('/mnt/IDAX_sandbox')


def live():
    backing=backing_files(list((ROOT/'runtime/aenv/firecracker-work').glob('*/native/image.json')))
    bodies=[];python=[]
    for proc in Path('/proc').glob('[0-9]*'):
        try:
            command=(proc/'cmdline').read_bytes()
            if b'/broker.py\0' in command:python.append(int(proc.name))
            if not os.readlink(proc/'exe').endswith('idax-native'):continue
            for fd in (proc/'fd').iterdir():
                stat=fd.stat();entry=backing.get((stat.st_dev,stat.st_ino))
                if not entry or entry[1]!='body':continue
                flags=next(line.split()[1] for line in (proc/'fdinfo'/fd.name).read_text().splitlines() if line.startswith('flags:'))
                bodies.append(dict(pid=int(proc.name),path=str(entry[0]),direct=bool(int(flags,8)&os.O_DIRECT)))
        except (FileNotFoundError,ProcessLookupError):pass
    assert not python,python
    assert bodies and all(row['direct'] for row in bodies),bodies
    return dict(python_brokers=python,body_io_fds=bodies)
