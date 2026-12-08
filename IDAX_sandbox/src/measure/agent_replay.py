#!/usr/bin/env python3
"""Replay the repository's frozen agent tool calls, preserving failed probes."""
import argparse
import csv
import json
import os
from pathlib import Path
import resource
import subprocess
import time

PIPE_ENV = '''# Stabilize bounded pipeline readers without suppressing pipefail.
head() {
  if [[ -p /dev/stdin ]]; then
    command head "$@"
    local idax_head_status=$?
    command cat >/dev/null
    return "$idax_head_status"
  else
    command head "$@"
  fi
}
'''


def main():
    parser=argparse.ArgumentParser();parser.add_argument('segment');parser.add_argument('branch');args=parser.parse_args()
    root=Path('/run/idax-trace');output=Path('/run/idax-results')/args.branch/args.segment
    output.mkdir(parents=True,exist_ok=True)
    os.environ.update(BRANCH=args.branch,ROUND=args.segment,MIXFS_WORKLOAD_ROOT=str(root))
    drain_head = os.environ.get('IDAX_REPLAY_DRAIN_HEAD') == '1'
    if drain_head:
        pipe_env = Path('/run/idax-pipe-env')
        pipe_env.write_text(PIPE_ENV)
        os.environ['BASH_ENV'] = str(pipe_env)
    records=[]
    with (root/'segments'/args.segment/'actions.tsv').open() as stream:
        for action in csv.DictReader(stream,delimiter='\t'):
            step=action['step'];started=time.monotonic_ns();before=resource.getrusage(resource.RUSAGE_CHILDREN)
            with (output/(step+'.stdout')).open('wb') as stdout,(output/(step+'.stderr')).open('wb') as stderr:
                try:
                    result=subprocess.run(['bash','-o','pipefail','-c',action['command']],cwd='/testbed',
                        stdout=stdout,stderr=stderr,timeout=300)
                    code=result.returncode
                except subprocess.TimeoutExpired:code=124
            after=resource.getrusage(resource.RUSAGE_CHILDREN)
            records.append(dict(step=step,exit_code=code,wall_ns=time.monotonic_ns()-started,
                cpu_seconds=after.ru_utime+after.ru_stime-before.ru_utime-before.ru_stime))
    # The manifest's historical hash column is intentionally not a gate.
    value=dict(segment=args.segment,branch=args.branch,actions=records,
        wall_ns=sum(r['wall_ns'] for r in records),cpu_seconds=sum(r['cpu_seconds'] for r in records),
        drain_head_pipelines=drain_head)
    (output/'result.json').write_text(json.dumps(value)+'\n')
    with (output/'patch.diff').open('wb') as stream:subprocess.run(['git','-C','/testbed','diff','--binary'],stdout=stream,check=True)
    print(json.dumps(value),flush=True)


if __name__=='__main__':main()
