import sys
import hashlib
import struct
import tempfile
import unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'scripts'))
from kernel_capabilities import detect_guest_capabilities, load_kernel_profile, supported_release, verify_census_helper
from guest_page_cache_control import snapshot


class KernelTests(unittest.TestCase):
    def test_split_kbuild_headers_are_resolved_without_changing_the_kernel(self):
        from host_file_pfn_query import probe_environment
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);build=root/'compiled';source=root/'linux'
            build.mkdir();(source/'include/linux').mkdir(parents=True)
            (source/'include/linux/kconfig.h').write_text('/* config */')
            (root/'build').symlink_to(build);(build/'source').symlink_to(source)
            env=probe_environment({},root)
            self.assertEqual(env['BPFTRACE_KERNEL_SOURCE'],str(source))
            self.assertEqual(env['BPFTRACE_KERNEL_BUILD'],str(build))
            self.assertEqual(probe_environment({'BPFTRACE_KERNEL_SOURCE':'explicit'},root)['BPFTRACE_KERNEL_SOURCE'],'explicit')

    def test_host_without_build_id_requires_live_btf_and_boot_identity(self):
        from vmm_page_evidence import kernel_identity,kernel_build_id,io_policy,IO_VERSION,IO_POLICY
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);proc=root/'proc';sysfs=root/'sys'
            (proc/'sys/kernel/random').mkdir(parents=True);(sysfs/'kernel/btf').mkdir(parents=True)
            (proc/'sys/kernel/osrelease').write_text('6.19.9-idax-asb-host')
            (proc/'version').write_text('exact build version')
            (proc/'sys/kernel/random/boot_id').write_text('2ea6177f-663d-4c90-8438-d699534376d5')
            (sysfs/'kernel/notes').write_bytes(struct.pack('<III',6,1,256)+b'Linux\0\0\0'+b'\0'*4)
            with self.assertRaises(FileNotFoundError):kernel_identity(proc,sysfs)
            btf=sysfs/'kernel/btf/vmlinux';btf.write_bytes(b'\x9f\xeb\x01'+b'\0'*21)
            value=kernel_identity(proc,sysfs)
            self.assertIsNone(value['gnu_build_id'])
            self.assertEqual(value['btf_sha256'],hashlib.sha256(btf.read_bytes()).hexdigest())
            body=dict(version=IO_VERSION,io_uring_policy=IO_POLICY,host_kernel_identity=value)
            self.assertTrue(io_policy(body))
            del value['boot_id']
            with self.assertRaises(ValueError):io_policy(body)
            with self.assertRaises(ValueError):kernel_build_id(b'broken',required=False)
            note=struct.pack('<III',4,4,3)+b'GNU\0'+b'abcd'
            self.assertEqual(kernel_build_id(note),'61626364')
            with self.assertRaises(ValueError):kernel_build_id(note+note,required=False)

    def test_census_requires_exact_kernel_and_helper_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            helper = Path(tmp)/'agent_cache.py';helper.write_text('def census(): return {}\n')
            profile = dict(sha256='a'*64, guest_census_kernel_sha256='a'*64,
                           guest_census_helper_sha256=hashlib.sha256(helper.read_bytes()).hexdigest())
            target = dict(guest_census_helper=str(helper), guest_census_kernel_sha256='a'*64)
            self.assertEqual(verify_census_helper(target, profile), helper)
            with self.assertRaisesRegex(ValueError, 'kernel build'):
                verify_census_helper(dict(target, guest_census_kernel_sha256='b'*64), profile)
            with self.assertRaisesRegex(ValueError, 'kernel build'):
                verify_census_helper(target, dict(profile, guest_census_kernel_sha256='b'*64))
            with self.assertRaisesRegex(ValueError, 'kernel build'):
                verify_census_helper(dict(target,guest_census_kernel_sha256=None),dict(profile,sha256=None,guest_census_kernel_sha256=None))
            helper.write_text('def census(): return {"changed": True}\n')
            with self.assertRaisesRegex(ValueError, 'helper bytes'):
                verify_census_helper(target, profile)

    def test_release_and_probes(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            for release in ('6.1.175', '6.19.9-idax-firecracker', '6.19.9-idax-asb-guest-diag'):
                self.assertTrue(detect_guest_capabilities(release, p, p)['supported_release'])
            self.assertFalse(supported_release('6.19.90'))
            target = p/'module/damon_reclaim/parameters/enabled'
            target.parent.mkdir(parents=True); target.write_text('N')
            self.assertTrue(detect_guest_capabilities('6.19.9', p, p)['has_damon_reclaim'])
            self.assertFalse(detect_guest_capabilities('6.19.9', p, p)['has_asb_pagecache'])
        self.assertTrue(load_kernel_profile(Path(__file__).resolve().parents[1]/'configs/kernel-profile.json')['damon_supported'])

    def test_fallback_never_claims_pfn(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp); (p/'sys/kernel/random').mkdir(parents=True)
            (p/'sys/kernel/random/boot_id').write_text('boot')
            (p/'meminfo').write_text('Cached: 12 kB\nActive(file): 8 kB\nInactive(file): 4 kB\n')
            (p/'vmstat').write_text('pgfault 1\npgmajfault 0\npgpgin 2\npgpgout 3\n')
            (p/'diskstats').write_text('8 0 vda 1 0 8 1 0 0 0 0 0 1 1 0 0 0 0\n')
            result = snapshot(p, p)
            self.assertEqual(result['cache_source'], 'meminfo_fallback')
            self.assertEqual(result['guest_cache_bytes'], 12288)
            self.assertIsNone(result['metadata'])
            with self.assertRaises(RuntimeError):snapshot(p, p, require_page_events=True)
