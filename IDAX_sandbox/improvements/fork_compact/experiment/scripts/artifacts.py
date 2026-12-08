#!/usr/bin/env python3
"""Publish small reports with lossless links to large raw observation arrays."""
import argparse
import json
from pathlib import Path

RESULTS=Path(__file__).resolve().parents[1]/'results'
LIMIT=1<<20


def load_report(cell,phase='p4'):
    directory=RESULTS/cell
    path=directory/f'{phase}-lab.json'
    if not path.exists():return None
    data=json.loads(path.read_text())
    if 'detail_report' in data:
        detail=(directory/data['detail_report']).resolve()
        assert detail.is_relative_to((directory/'runs').resolve()),detail
        return json.loads(detail.read_text())
    return data


def compact_report(path):
    if path.stat().st_size<LIMIT:return None
    original=path.read_bytes();data=json.loads(original)
    assert 'detail_report' not in data,'summary itself exceeds size limit'
    labs=list(path.parent.glob('runs/lab-*'));assert len(labs)==1,path
    raw=labs[0]/(path.stem+'-full.json')
    if raw.exists():assert raw.read_bytes()==original,raw
    else:raw.write_bytes(original)
    data['detail_report']=str(raw.relative_to(path.parent))
    data['detail_note']='Repeated observation/capture arrays remain unmodified in detail_report.'
    for run in data.get('runs',[]):
        fields={key:len(run[key]) for key in ('observations','capture_timings','fork_intervals') if key in run}
        for key in fields:del run[key]
        run['detail_field_counts']=fields
    payload=json.dumps(data,indent=2)+'\n'
    assert len(payload.encode())<LIMIT,(path,len(payload.encode()))
    path.write_text(payload)
    return dict(summary=str(path.relative_to(RESULTS)),bytes=path.stat().st_size,
                detail=str(raw.relative_to(RESULTS)),detail_bytes=raw.stat().st_size)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('cells',nargs='+')
    args=parser.parse_args()
    for cell in args.cells:
        result=compact_report(RESULTS/cell/'p4-lab.json')
        if result:print(json.dumps(result))


if __name__=='__main__':main()
