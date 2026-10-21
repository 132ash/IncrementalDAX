#!/bin/bash
# All devices below are disposable disks supplied by run-guest.py.
set -euo pipefail
uname -r
case "$(uname -r)" in
    *-kasan)
        zcat /proc/config.gz > /run/kernel.config
        grep -qx CONFIG_KASAN=y /run/kernel.config
        grep -qx CONFIG_PROVE_LOCKING=y /run/kernel.config
        test -d /sys/kernel/debug/failslab
        test -d /sys/kernel/debug/fail_page_alloc
        echo KASAN_LOCKDEP_FAULT_ENV_PASS
        ;;
    *-kcsan | *-kcsan-strict)
        zcat /proc/config.gz > /run/kernel.config
        grep -qx CONFIG_KCSAN=y /run/kernel.config
        if grep -qx CONFIG_KCSAN_STRICT=y /run/kernel.config; then
            echo KCSAN_MODE_STRICT
        else
            echo KCSAN_MODE_DEFAULT
        fi
        test -e /sys/kernel/debug/kcsan
        test -d /sys/kernel/debug/fail_page_alloc
        echo KCSAN_FAULT_ENV_PASS
        ;;
esac
for tool in gcc python3 mkfs.ext4 debugfs dmsetup xfs_io fio trace-cmd getfattr setfacl; do
    command -v "$tool"
done
test -x /opt/xfstests/check
test -x /opt/xfstests/ltp/fsx
test -x /opt/xfstests/ltp/fsstress
echo 'dax_iomap_rw dax_iomap_fault' > /trace/set_ftrace_filter
echo function > /trace/current_tracer
mount -t ext4 -o ro,noload,dax=always /dev/pmem0 /mnt
/usr/local/bin/dax-probe
echo 0 > /trace/tracing_on
grep 'dax_iomap_' /trace/trace
grep -q dax_iomap_rw /trace/trace
grep -q dax_iomap_fault /trace/trace
echo nop > /trace/current_tracer

# Check actual writeable filesystem test tooling, not just executable presence.
mkfs.ext4 -q -F /dev/vdb
mkfs.ext4 -q -F /dev/vdc
mount /dev/vdb /test
mount /dev/vdc /scratch
mkdir -p /test/work
/opt/xfstests/ltp/fsstress -d /test/work -n 100 -p 2 -s 321
/opt/xfstests/ltp/fsx -N 500 -S 321 /test/fsx-file
umount /scratch
cat > /opt/xfstests/local.config <<'EOF'
export FSTYP=ext4
export TEST_DEV=/dev/vdb
export TEST_DIR=/test
export SCRATCH_DEV=/dev/vdc
export SCRATCH_MNT=/scratch
EOF
cd /opt/xfstests
./check generic/001 | tee /run/xfstests.log
grep -q 'Passed all 1 tests' /run/xfstests.log

# Local delayed-source endpoint: A13 can extend this with per-request faults.
python3 -m http.server 8080 --bind 127.0.0.1 --directory /mnt > /run/http.log 2>&1 &
server=$!
trap 'kill "$server" 2>/dev/null || true' EXIT
python3 - <<'PY'
import time, urllib.request
for attempt in range(50):
    try:
        data = urllib.request.urlopen('http://127.0.0.1:8080/payload', timeout=1).read()
        assert data == b'A' * 4096 + b'B' * 4096
        print('LOCAL_HTTP_PASS')
        break
    except OSError:
        time.sleep(0.1)
else:
    raise RuntimeError('local HTTP fixture unavailable')
PY
if dmesg | grep -E 'BUG:|WARNING:|KASAN:|KCSAN:|possible circular locking'; then
    echo 'Unexpected guest kernel diagnostic' >&2
    exit 1
fi
