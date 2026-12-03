"""Targeted invalid-state checks after the diagnostic task has completed."""
import os
import struct
from pathlib import Path
from native_memory import merge_ranges, prefault
from prefault_group import PrefaultGroup, HEADER
from qmp import QMPError


def check(session,record):
    guest=session.guest
    qmp=guest.vm.qmp
    results=[]
    def state_fds():
        return [os.readlink(p) for p in Path(f'/proc/{guest.vm.process.pid}/fd').iterdir()
                if 'idax-restore-group' in os.readlink(p) or 'idax-prefault' in os.readlink(p)]
    qmp.execute('stop')
    try:
        for name,field,value in [('generation',2,999999),('inode',6,0),('completion',8,2)]:
            group=PrefaultGroup(record)
            guest.prefault_group=group
            try:
                os.pwrite(group.fd,struct.pack('<Q',value),HEADER.size+field*8)
                try:
                    prefault(guest,merge_ranges(record['hot_ranges'],gap=64<<10))
                except QMPError as error:
                    assert 'source identity' in str(error), str(error)
                    assert qmp.execute('query-status')['status']=='paused'
                    assert not state_fds(),state_fds()
                    results.append(dict(case=name,rejected=True,paused=True,state_fds=[],error=str(error)))
                else:
                    raise AssertionError('invalid shared source state accepted')
            finally:
                group.close()
                guest.prefault_group=None
    finally:
        qmp.execute('cont')
    return results
