"""Exact-byte checks for newly sealed small files and fixed overwrites."""
import mmap
import os
import resource
import time

VIEWS=[]


def command(root, req):
    directory=root/'lightweight-k3';action=req['action']
    before=resource.getrusage(resource.RUSAGE_SELF);started=time.perf_counter_ns()
    if action=='create':
        directory.mkdir()
        for n in range(2048):(directory/str(n)).write_bytes(b'Q'*16384)
        with (root/'chain').open('r+b') as file:file.write(b'R'*65536)
        result=dict(created_bytes=32<<20,modified_existing_bytes=65536)
    elif action=='write':
        byte=0x40+req['generation']
        for n in range(4):
            with (directory/str(n)).open('r+b') as file:file.write(bytes([byte])*16384)
        result=dict(modified_bytes=65536)
    elif action=='scan':
        soft,hard=resource.getrlimit(resource.RLIMIT_NOFILE)
        if soft<8192:resource.setrlimit(resource.RLIMIT_NOFILE,(min(8192,hard),hard))
        for view in VIEWS:view.close()
        VIEWS.clear()
        for n in range(2048):
            with (directory/str(n)).open('rb') as file:
                view=mmap.mmap(file.fileno(),0,access=mmap.ACCESS_READ)
            assert view[:]==bytes([0x40+req['generation'] if n<4 else ord('Q')])*16384
            VIEWS.append(view)
        with (root/'chain').open('rb') as file:assert file.read(65536)==b'R'*65536
        result=dict(verified_files=2048,verified_bytes=32<<20,existing_version=True)
    elif action=='touch':
        assert len(VIEWS)==2048
        for n,view in enumerate(VIEWS):
            assert view[:]==bytes([0x40+req['generation'] if n<4 else ord('Q')])*16384
        result=dict(verified_files=2048,verified_bytes=32<<20)
    elif action=='close':
        for view in VIEWS:view.close()
        VIEWS.clear();result=dict(closed=True)
    elif action=='unvisited':
        extra=root/'k3-unvisited';extra.mkdir(exist_ok=True)
        for n in range(req['first'],req['last']):(extra/str(n)).write_bytes(b'U'*4096)
        result=dict(files=req['last'])
    else:raise ValueError(action)
    after=resource.getrusage(resource.RUSAGE_SELF)
    return dict(result,elapsed_ns=time.perf_counter_ns()-started,
        user_ns=round((after.ru_utime-before.ru_utime)*1e9),
        system_ns=round((after.ru_stime-before.ru_stime)*1e9))
