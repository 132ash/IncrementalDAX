"""Connect server-streaming client, executed inside the orchestrator network namespace."""
import base64
import http.client
import json
import struct
import sys


def decode(stream):
    out, err, code, ended = bytearray(), bytearray(), None, False
    while header := stream.read(5):
        flags, length = struct.unpack('>BI', header)
        body = stream.read(length)
        if len(body) != length or ended or flags not in (0, 2):
            raise ValueError('invalid Connect frame')
        msg = json.loads(body)
        if flags == 2:
            if msg.get('error'):
                raise RuntimeError(msg['error'])
            ended = True
            continue
        event = msg['event']
        for key, data in event.get('data', {}).items():
            {'stdout':out, 'stderr':err}[key].extend(base64.b64decode(data, validate=True))
        if 'end' in event:
            if not event['end'].get('exited') or (event['end'].get('error') and not event['end'].get('exitCode')):
                raise RuntimeError(event['end'])
            code = int(event['end'].get('exitCode', 0))
    if not ended or code is None:
        raise ValueError('missing process exit or Connect trailer')
    return dict(exit_code=code,stdout=out.decode(errors='replace'),stderr=err.decode(errors='replace'))


def execute(sid, argv, timeout):
    body=json.dumps(dict(process=dict(cmd=argv[0],args=argv[1:]),stdin=False)).encode()
    c=http.client.HTTPConnection('127.0.0.1',5007,timeout=timeout)
    try:
        c.request('POST','/process.Process/Start',struct.pack('>BI',0,len(body))+body,{
            'Content-Type':'application/connect+json','Connect-Protocol-Version':'1',
            'Authorization':'Basic cm9vdDo=','E2b-Sandbox-Id':sid,'E2b-Sandbox-Port':'49983'})
        r=c.getresponse()
        if r.status!=200:raise RuntimeError((r.status,r.read()))
        return decode(r)
    finally:c.close()


if __name__=='__main__':
    print(json.dumps(execute(sys.argv[1],json.load(sys.stdin),float(sys.argv[2]))))
