"""Run unchanged P2 and extend its evidence with process/FD/O_DIRECT checks."""
from pathlib import Path
import sys
import os
import json
ROOT=Path('/mnt/IDAX_sandbox')
sys.path[:0]=[str(ROOT/'tests'),str(ROOT/'scripts')]
import p2
from lifecycle import native_server_fds
from observe import backing_files

before=native_server_fds()
original=p2.command
audits=[]
def command(socket,request,*args,**kwargs):
    result=original(socket,request,*args,**kwargs)
    if request.get('op')!='probe-mmap':return result
    backing=backing_files(list((ROOT/'runtime/aenv/firecracker-work').glob('*/native/image.json')))
    direct=[];python=[]
    for proc in Path('/proc').glob('[0-9]*'):
        try:
            cmd=(proc/'cmdline').read_bytes()
            if b'/broker.py\0' in cmd:python.append(int(proc.name))
            if not os.readlink(proc/'exe').endswith('idax-native'):continue
            for fd in (proc/'fd').iterdir():
                st=fd.stat();entry=backing.get((st.st_dev,st.st_ino))
                if not entry or entry[1]!='body':continue
                flags=next(line.split()[1] for line in (proc/'fdinfo'/fd.name).read_text().splitlines() if line.startswith('flags:'))
                direct.append(dict(path=str(entry[0]),direct=bool(int(flags,8)&os.O_DIRECT)))
        except FileNotFoundError:pass
    assert not python,python
    assert direct and all(row['direct'] for row in direct),direct
    audits.append(dict(python_brokers=python,body_io_fds=direct))
    return result
p2.command=command
p2.main()
report=json.loads((ROOT/'results/p2.json').read_text())
report['cleanup']['new_native_server_fds']=[row for row in native_server_fds() if row not in before]
report['broker_audits']=audits
report['passed']=report['passed'] and bool(audits) and not report['cleanup']['new_native_server_fds']
(ROOT/'results/p2.json').write_text(json.dumps(report,indent=2)+'\n')
assert report['passed'],report
