import asyncio
import io
import json
from pathlib import Path
import struct
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock,Mock,patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
from backend_profiles import PROFILES,get_profile
from e2b_envd import decode
from e2b_runtime import E2BBackend,E2BSession,kernel_profile


def frame(flag,value):
    data=json.dumps(value).encode()
    return struct.pack('>BI',flag,len(data))+data


class ExternalTests(unittest.TestCase):
    def test_external(self):
        self.assertEqual(len(PROFILES),5);self.assertNotIn('e2b',PROFILES)
        p=get_profile('e2b');self.assertTrue(p['external_baseline']);self.assertFalse(p['ksm'] or p['damon'])
        with self.assertRaises(ValueError):kernel_profile(dict(work_dir='.',sha256='bad',expected_release_prefix='6.1.158'))

    def test_frames(self):
        data=frame(0,{'event':{'data':{'stdout':'b2s='}}})+frame(0,{'event':{'end':{'exited':True,'exitCode':7,'error':'exit status 7'}}})
        self.assertEqual(decode(io.BytesIO(data+frame(2,{}))),{'stdout':'ok','stderr':'','exit_code':7})
        with self.assertRaises(ValueError):decode(io.BytesIO(data))
        with self.assertRaises(RuntimeError):decode(io.BytesIO(data+frame(2,{'error':{'message':'bad'}})))

    def test_lifecycle(self):
        async def run(out):
            s=Mock();s.work=out;s.templates={'task':dict(build_id='base',source_digest='pin',memory_mib=4096,base_commit='rev')}
            s.resolve.side_effect=[dict(pid=1),dict(pid=2),dict(pid=3)]
            b=E2BBackend(s,out)
            b.command=AsyncMock(side_effect=[{'stdout':'6.1.158+\n'},{'stdout':'rev\n'},{}])
            sid=await b.create({'spec':dict(task_id='task',image={'digest':'pin'},memory_mib=4096)})
            snap=await b.snapshot(sid);self.assertEqual(b.pids[sid]['pid'],2)
            child=await b.fork(snap);s.rpc.assert_called_with('fork',child,snap,memory=4096)
            b.command=AsyncMock(return_value={'stdout':json.dumps({'tool_wall_ns':1,'exit_code':7})})
            self.assertEqual((await b.exec(child,dict(command='exit 7',timeout=75)))['exit_code'],7)
            self.assertEqual(b.command.await_args.kwargs['timeout'],75)
            await b.delete_snapshot(snap)
            with self.assertRaises(RuntimeError):b.release_snapshots()
            await b.delete(child);await b.delete(sid);d=out/'templates'/snap;d.mkdir(parents=True);base=d.parent/'base';base.mkdir()
            b.release_snapshots();self.assertFalse(d.exists());self.assertTrue(base.exists())
        with tempfile.TemporaryDirectory() as d:asyncio.run(run(Path(d)))

    def test_cleanup_detects_residue(self):
        with tempfile.TemporaryDirectory() as d:
            s=object.__new__(E2BSession);s.work=Path(d);s.cg=s.work/'cg';s.cg.mkdir();s.created=False;s.proc=None;s.net=s.work/'run';s.base_nbd={}
            with patch('e2b_runtime.active_nbd',return_value={'nbd3':'42'}),patch('subprocess.check_output',return_value=''):
                receipt=s.close()
            self.assertFalse(receipt['verified']);self.assertTrue(receipt['cgroup']);self.assertIn('nbd3',receipt['nbd'])
