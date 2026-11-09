"""Large memory-version fixture and per-page host identity observations."""
import gzip
import json
from pathlib import Path
import re
import subprocess


def fixture(root, work, mib):
    tree = work / 'tree/dir'
    tree.mkdir(parents=True)
    with (tree / 'payload').open('wb') as output:
        for _ in range(mib):
            output.write(b'B' * (1 << 20))
    raw = work / 'prepared.ext4'
    with raw.open('wb') as output:
        output.truncate(1024 << 20)
    subprocess.run(['mkfs.ext4', '-q', '-F', '-b', '4096', '-d', str(tree.parent), str(raw)], check=True)
    subprocess.run([str(root / 'target/release/idax-filesystem-fixture'), str(raw), str(work / 'normalized')], check=True)
    return json.loads((work / 'normalized/manifest.json').read_text())


def observe(root, work, guests, reports, phase):
    requests = []
    for guest, report in zip(guests, reports):
        hvas = []
        previous = None
        for gfn in report['gfns']:
            if previous is None or gfn != previous + 1:
                answer = guest.qmp.execute('human-monitor-command', {'command-line': f'gpa2hva {gfn * 4096:#x}'})
                hva = int(re.search(r'is (0x[0-9a-f]+)', answer)[1], 16)
            else:
                hva += 4096
            hvas.append(hva)
            previous = gfn
        requests.append(dict(pid=guest.process.pid, hvas=hvas))
    request = work / f'{phase}-requests.json'
    request.write_text(json.dumps(requests))
    pages = json.loads(subprocess.check_output(['sudo', '-n', 'python3', str(root / 'benchmarks/support/host_pages.py'), str(request)]))
    (work / f'{phase}-pages.json.gz').write_bytes(gzip.compress(json.dumps(pages).encode(), mtime=0))
    assert not any(p['ksm'] for vm in pages for p in vm['pages'])
    return [[p['pfn'] for p in vm['pages']] for vm in pages]
