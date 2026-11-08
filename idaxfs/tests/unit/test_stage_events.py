"""Real inotify wakeups, idle behavior and shutdown of the staging worker."""
import copy
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
ROOT=next(p for p in Path(__file__).resolve().parents if (p/'Cargo.toml').is_file())
sys.path.insert(0,str(ROOT/'linux/qemu'))
from staging import StagedUpper

class Service:
    def __init__(self, directory):
        self.directory=directory
        path=directory/'upper.data';path.write_bytes(b'H'*8192)
        st=path.stat();identity=dict(device=st.st_dev,inode=st.st_ino,epoch=1)
        self.status=dict(path=str(path),identity=identity,sequence=1,
                         pages=[dict(identity=identity,logical=0,sequence=1,offset=4096)])
    def call(self,command,**kwargs):
        if command=='prepare':return {}
        assert command=='status'
        return copy.deepcopy(self.status)

class StageEventTests(unittest.TestCase):
    def test_change_wakes_idle_worker_and_finalization_drains(self):
        with tempfile.TemporaryDirectory() as directory:
            service=Service(Path(directory));stage=StagedUpper(service,budget=0)
            try:
                def wait_for(predicate):
                    deadline=time.monotonic()+3
                    while not predicate():
                        if stage.error:raise stage.error
                        self.assertLess(time.monotonic(),deadline)
                        time.sleep(.005)
                wait_for(lambda: stage.metrics['full_polls']>=2)
                time.sleep(.03)
                before=stage.metrics['full_polls'];time.sleep(.12)
                self.assertEqual(stage.metrics['full_polls'],before)
                service.status['sequence']=2;service.status['pages'][0]['sequence']=2
                with open(service.status['path'],'r+b',buffering=0) as stream:
                    stream.seek(4096);stream.write(b'J')
                wait_for(lambda: stage.latest[0]['sequence']==2)
                self.assertGreater(stage.metrics['event_wakes'],0)
                before=stage.metrics['full_polls']
                with open(service.status['path'],'r+b',buffering=0) as stream:
                    for sequence in range(3, 103):
                        service.status['sequence']=sequence
                        service.status['pages'][0]['sequence']=sequence
                        stream.seek(4096);stream.write(b'K')
                wait_for(lambda: stage.latest[0]['sequence']==102)
                self.assertLessEqual(stage.metrics['full_polls']-before,3)
                start=time.monotonic();result=stage.finalize()
                self.assertLess(time.monotonic()-start,.2)
                self.assertEqual(result['sequence'],102)
            finally:stage.close()

if __name__=='__main__':unittest.main()
