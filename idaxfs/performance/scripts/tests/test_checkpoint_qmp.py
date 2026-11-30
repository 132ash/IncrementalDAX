"""Concurrent QMP callers retain response ownership on one connection."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import socket
import sys
import tempfile
import threading
import unittest
sys.path.insert(0,str(Path(__file__).resolve().parents[3]/'linux/qemu'))
from qmp import QMP,QMPError


class TransportTests(unittest.TestCase):
    def test_serialized_callers_receive_their_own_response(self):
        with tempfile.TemporaryDirectory() as directory:
            path=str(Path(directory)/'qmp');server=socket.socket(socket.AF_UNIX);server.bind(path);server.listen(1)
            errors=[]
            def serve():
                try:
                    connection,_=server.accept()
                    with connection,connection.makefile('rwb',buffering=0) as stream:
                        stream.write(b'{"QMP":{}}\n')
                        while line:=stream.readline():
                            req=json.loads(line)
                            stream.write((json.dumps(dict(id=req['id'],**{'return':req['arguments']}))+'\n').encode())
                except BaseException as error:errors.append(error)
            thread=threading.Thread(target=serve);thread.start()
            client=QMP(path)
            try:
                with ThreadPoolExecutor(max_workers=4) as pool:
                    rows=list(pool.map(lambda n:client.execute('probe',dict(number=n)),range(32)))
                self.assertEqual(rows,[dict(number=n) for n in range(32)])
                self.assertGreaterEqual(client.last_timing['lock_wait_ns'],0)
            finally:client.close();thread.join(5);server.close()
            self.assertFalse(thread.is_alive());self.assertEqual(errors,[])


if __name__=='__main__':unittest.main()
