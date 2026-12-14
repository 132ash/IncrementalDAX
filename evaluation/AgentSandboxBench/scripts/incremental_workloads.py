"""Offline guest stages for JVM, safetensors inference and Yelp FastText training.

Inputs are copied into the guest before timing. Setup installs/materializes them
inside the timed runtime prefix, so the resulting hot set is not a baked base.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tarfile
import xml.etree.ElementTree as ET

INPUT = Path('/opt/asb-input')
WORK = Path('/opt/asb-work')


def reread_evidence(lines, written_files):
    """Count successful read-family syscall bytes to files materialized in setup.

    This is logical read traffic (including repeated reads and validation), not
    disk traffic or distinct resident bytes. mmap faults are not counted, so the
    total is a lower bound when a runtime also uses mmap.
    """
    pending={};counts={}
    for line in lines:
        match=re.match(r'^(?:\[pid\s+(\d+)\]|(\d+))\s+(.*)',line.strip())
        pid,body=(next(v for v in match.groups()[:2] if v),match[3]) if match else ('main',line.strip())
        if '<unfinished ...>' in body:
            pending[pid]=body.split('<unfinished ...>',1)[0];continue
        if body.startswith('<... '):
            if pid not in pending:continue
            body=pending.pop(pid)+body.split('resumed>',1)[-1]
        match=re.match(r'(?:read|pread64|readv|preadv|preadv2)\(\d+<([^>]+)>.*\)\s+=\s+(\d+)\b',body)
        if match and match[1] in written_files:
            counts[match[1]]=counts.get(match[1],0)+int(match[2])
    return dict(runtime_reread_bytes=sum(counts.values()),reread_files=len(counts),
                reread_scope='successful read-family bytes to setup-created hot paths; repeated and validation reads included; mmap faults excluded (lower bound)',
                incomplete_read_syscalls=len(pending))


def digest(path):
    value=hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda:stream.read(1<<20),b''):value.update(block)
    return value.hexdigest()


def unpack(name, destination):
    destination.mkdir(parents=True,exist_ok=True)
    with tarfile.open(INPUT/name) as archive:
        # Reject absolute/traversing entries and links even on older guest Python.
        for member in archive.getmembers():
            target=(destination/member.name).resolve()
            if not target.is_relative_to(destination.resolve()) or member.isdev():raise ValueError('unsafe archive entry')
            if member.issym() or member.islnk():
                target=(target.parent/member.linkname).resolve() if member.issym() else (destination/member.linkname).resolve()
                if not target.is_relative_to(destination.resolve()):raise ValueError('unsafe archive link')
        archive.extractall(destination,filter='data')


def setup(task, manifest):
    WORK.mkdir(parents=True,exist_ok=False)
    for name,row in manifest['files'].items():
        if digest(INPUT/name)!=row['sha256']:raise ValueError('guest input hash mismatch: '+name)
    if task=='apache__logging-log4j2':
        for name in ('jdk','maven','maven-repo','project'):unpack(name+'.tar',WORK/name)
        env=jvm_env()
        version=subprocess.check_output([str(WORK/'jdk/bin/java'),'-version'],stderr=subprocess.STDOUT,text=True,env=env)
        if 'version "17' not in version:raise ValueError('Java 17 required')
        # The pinned offline Maven cache contains plugin/dependency artifacts.
        subprocess.run([str(WORK/'maven/bin/mvn'),'-o','-Dmaven.repo.local='+str(WORK/'maven-repo'),
                        '-DskipTests','test-compile'],cwd=WORK/'project',env=env,check=True)
        directories=[WORK/'jdk',WORK/'maven-repo',WORK/'project/target']
    else:
        unpack('wheels.tar',WORK/'wheels')
        subprocess.run(['python3','-m','pip','install','--no-index','--find-links',str(WORK/'wheels'),
                        '--require-hashes','-r',str(INPUT/'requirements.lock')],check=True)
        if task=='hf-model-inference':
            unpack('model.tar',WORK/'model')
            weights=WORK/'model/model.safetensors'
            if weights.stat().st_size!=267832558 or digest(weights)!=manifest['weights_sha256']:
                raise ValueError('pinned safetensors weights differ')
            directories=[WORK/'model']
        else:
            import pandas as pd
            data=pd.read_parquet(INPUT/'yelp-train.parquet')
            test=pd.read_parquet(INPUT/'yelp-test.parquet')
            # Holdout comes from the pinned test split, never the training rows.
            for name,frame in (('train',data),('test',test)):
                with (WORK/(name+'.txt')).open('w') as stream:
                    for label,text in zip(frame['label'],frame['text']):
                        stream.write('__label__'+str(int(label)+1)+' '+' '.join(str(text).split())+'\n')
            directories=[WORK/'train.txt',WORK/'test.txt']
    files={str(p):p.stat().st_size for directory in directories for p in
           ([directory] if directory.is_file() else directory.rglob('*')) if p.is_file()}
    (WORK/'runtime-files.json').write_text(json.dumps(files)+'\n')
    return dict(exit_code=0,setup_complete=True,runtime_written_bytes=sum(files.values()),
                hot_paths=list(map(str,directories)))


def jvm_env():
    return dict(os.environ,JAVA_HOME=str(WORK/'jdk'),PATH=str(WORK/'jdk/bin')+':'+os.environ['PATH'])


def run(task, manifest):
    if task=='apache__logging-log4j2':
        for report in (WORK/'project').rglob('surefire-reports/TEST-*.xml'):report.unlink()
        args=[str(WORK/'maven/bin/mvn'),'-o','-Dmaven.repo.local='+str(WORK/'maven-repo'),'test']
        if os.environ.get('ASB_TEST_SELECTOR'):args.append('-Dtest='+os.environ['ASB_TEST_SELECTOR'])
        subprocess.run(args,cwd=WORK/'project',env=jvm_env(),check=True)
        suites=[ET.parse(p).getroot() for p in (WORK/'project').rglob('surefire-reports/TEST-*.xml')]
        return dict(exit_code=0,java_major=17,tests=sum(int(s.get('tests',0)) for s in suites),
                    failures=sum(int(s.get('failures',0))+int(s.get('errors',0)) for s in suites))
    if task=='hf-model-inference':
        os.environ.update(HF_HUB_OFFLINE='1',TRANSFORMERS_OFFLINE='1')
        from transformers import pipeline
        from safetensors import safe_open
        path=WORK/'model/model.safetensors'
        with safe_open(str(path),framework='pt',device='cpu') as weights:
            if not list(weights.keys()):raise ValueError('empty safetensors mmap')
        infer=pipeline('text-classification',model=str(WORK/'model'),tokenizer=str(WORK/'model'),device=-1)
        values=infer(['This movie is wonderful.','This movie is terrible.'])
        return dict(exit_code=0,predictions=[v['label'] for v in values],weights_bytes=path.stat().st_size,
                    weights_sha256=digest(path),expected_weights_sha256=manifest['weights_sha256'])
    import fasttext
    model=fasttext.train_supervised(input=str(WORK/'train.txt'),lr=float(os.environ.get('ASB_LR','0.5')),
        epoch=int(os.environ.get('ASB_EPOCHS','5')),dim=50,wordNgrams=2,bucket=200000,thread=1)
    path=WORK/'model.bin';model.save_model(str(path))
    count,precision,_=model.test(str(WORK/'test.txt'))
    return dict(exit_code=0,model_bytes=path.stat().st_size,accuracy=precision,evaluation_examples=count,
                validation_scope='pinned public holdout; not the benchmark private hidden test')


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('task',choices=('apache__logging-log4j2','hf-model-inference','train-fasttext'))
    parser.add_argument('stage',choices=('setup','run'));args=parser.parse_args()
    manifest=json.loads((INPUT/'assets.json').read_text())
    if args.stage=='run' and os.environ.get('ASB_PROFILE_IO')=='1' and os.environ.get('ASB_UNDER_TRACE')!='1':
        tracer=str(INPUT/'strace') if (INPUT/'strace').is_file() else shutil.which('strace')
        if not tracer:raise RuntimeError('profiling needs guest strace or --strace with a local static executable')
        trace=WORK/'read-syscalls.trace'
        subprocess.run([tracer,'-f','-qq','-yy','-s','0','-e','trace=read,pread64,readv,preadv,preadv2',
                        '-o',str(trace),'python3',__file__,args.task,'run'],
                       env=dict(os.environ,ASB_UNDER_TRACE='1'),check=True)
        value=json.loads((WORK/'run-result.json').read_text())
        with trace.open() as lines:value.update(reread_evidence(lines,json.loads((WORK/'runtime-files.json').read_text())))
        (WORK/'profile-io.json').write_text(json.dumps(value)+'\n')
        print('ASB_RESULT='+json.dumps(value),flush=True)
        return
    value=(setup if args.stage=='setup' else run)(args.task,manifest)
    (WORK/(args.stage+'-result.json')).write_text(json.dumps(value)+'\n')
    print('ASB_RESULT='+json.dumps(value),flush=True)


if __name__=='__main__':main()
