#!/usr/bin/env python3
"""Keep complete page coordinates reviewable without committing large RAM logs."""
import csv
import json
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]
columns=['offset','gpa','hva','host_pfn','source_device','source_inode','source_offset']


def main():
    output=ROOT/'results/evidence';output.mkdir(exist_ok=True)
    index=[]
    for phase in ('p1','p2','p3'):
        report=json.loads((ROOT/f'results/{phase}-lab.json').read_text())
        assert report['passed'],phase+' is not an accepted run'
        run=ROOT/report['run']
        # Some phase reports name the laboratory result directory rather than
        # the inner test run. Search only inside that accepted laboratory.
        if not run.exists():raise FileNotFoundError(run)
        for source in sorted(run.rglob('*.json')):
            if not source.name.startswith(('mapping-','fork-chain-','repository-chain')):continue
            value=json.loads(source.read_text());pages=value.get('pages',[])
            if not pages:continue
            target=output/(phase+'-'+source.stem+'.csv')
            with target.open('w',newline='') as stream:
                writer=csv.DictWriter(stream,fieldnames=columns,extrasaction='ignore',lineterminator='\n')
                writer.writeheader();writer.writerows(pages)
            assert target.stat().st_size<1<<20,'split proof file before committing'
            index.append(dict(phase=phase,raw=str(source.relative_to(ROOT)),csv=target.name,
                pages=len(pages),guest_inode=value['inode'],byte_sum=value['sum']))
    (output/'index.json').write_text(json.dumps(index,indent=2)+'\n')
    print(json.dumps(index,indent=2))


if __name__=='__main__':main()
