"""Write measurement records and release experiment-owned runtime directories."""
import json
import subprocess

def save(path, value):
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False) + '\n')


def inactive(paths):
    # Read root-owned daemons as well as ordinary QEMU processes.
    code = '''import json,os,pathlib,sys
roots=[str(pathlib.Path(p).resolve())+'/' for p in sys.argv[1:]]
busy=[]
for proc in pathlib.Path('/proc').glob('[0-9]*'):
 for fd in list((proc/'fd').glob('*'))+[proc/'cwd']:
  try: target=os.readlink(fd)
  except (FileNotFoundError,ProcessLookupError): continue
  if any(target.rstrip('/')+'/'==r or target.startswith(r) for r in roots):
   busy.append(dict(pid=int(proc.name),path=target))
print(json.dumps(busy))'''
    busy = json.loads(subprocess.check_output(
        ['sudo', '-n', 'python3', '-c', code, *map(str, paths)], text=True))
    if busy:
        raise RuntimeError(f'test directories still in use: {busy}')
    mounts = subprocess.check_output(['findmnt', '-rn', '-o', 'TARGET,SOURCE'], text=True)
    if any(str(path) in mounts for path in paths):
        raise RuntimeError('a test directory is still mounted')

