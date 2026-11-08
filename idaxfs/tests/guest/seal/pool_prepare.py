"""Exercise the guest range ABI while the file layout is fixed."""
import errno
import fcntl
import os
import struct
from pathlib import Path

def check(control, view, binding, fd):
    request=bytearray(32+56*16)
    position = 4*4096
    struct.pack_into('=QQIIII',request,0,position,4096,0,0,16,0)
    fcntl.ioctl(fd,0xc020660b,request,True)
    logical, physical = struct.unpack_from('=QQ',request,32)
    physical += position-logical
    code=(3<<30)|(56<<16)|(ord('I')<<8)|32
    def prepare(**kw):
        values=dict(id=view,reserved=0,binding=binding['index'],generation=binding['generation'],
                    offset=physical,length=4096,prepared_pages=0,elapsed_ns=0)
        values.update(kw)
        data=bytearray(struct.pack('=II6Q',*values.values()))
        fcntl.ioctl(control,code,data,True)
        return struct.unpack('=II6Q',data)[-2]
    for kw, expected in ((dict(reserved=1),errno.EINVAL),(dict(binding=binding['index']+1),errno.ESTALE),
                         (dict(generation=binding['generation']+1),errno.ESTALE),
                         (dict(offset=1),errno.ERANGE),(dict(length=0),errno.ERANGE),
                         (dict(length=(16<<20)+4096),errno.ERANGE),
                         (dict(offset=(1<<64)-4096),errno.ERANGE)):
        try:prepare(**kw)
        except OSError as error:assert error.errno==expected,(kw,error)
        else:raise AssertionError(kw)
    def status(offset):
        data=bytearray(80)
        struct.pack_into('=IIQ',data,0,view,0,offset)
        fcntl.ioctl(control,(3<<30)|(80<<16)|(ord('I')<<8)|5,data,True)
        return struct.unpack_from('=I',data,4)[0]
    original_file=os.pread(fd,8*4096,0)
    assert prepare(length=4*4096)==4
    assert all(status(physical+i*4096)==0 for i in range(4))
    assert os.pread(fd,8*4096,0)==original_file
    first=prepare();repeat=prepare()
    assert first==repeat==1
    original=os.pread(fd,4096,position)
    assert os.pwrite(fd,original,position)==4096
    assert prepare()==0
    assert os.pread(fd,4096,position)==original
    # Activate a reserved descriptor through a partial write and a failed
    # full write; leave the final descriptor unused through the later seal.
    assert os.pwrite(fd,original_file[5*4096+17:5*4096+48],5*4096+17)==31
    failure=Path('/sys/module/pool/parameters/pool_fail_pid')
    if failure.exists():
        failure.with_name('pool_fail_after').write_text('0')
        failure.write_text(str(os.getpid()))
        try:
            os.pwrite(fd,original_file[6*4096:7*4096],6*4096)
        except OSError as error:
            assert error.errno==errno.ENOMEM
        else:
            raise AssertionError('prepared allocation injection did not fail')
        finally:
            failure.write_text('0')
        assert status(physical+2*4096)==0
    assert os.pwrite(fd,original_file[6*4096:7*4096],6*4096)==4096
    assert status(physical+3*4096)==0
    os.fsync(fd)
    assert os.pread(fd,8*4096,0)==original_file
    return dict(invalid_requests=7,shared_slot_replayed=True,private_slot_skipped=True,
                prepared_partial_write=True,unused_slot_shared=True,
                prepared_failure_retry=failure.exists())
