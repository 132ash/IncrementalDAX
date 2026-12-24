#!/bin/busybox sh
# Disposable QEMU guest, no network or guest access to host filesystems.
set -eu
/bin/busybox --install -s /bin
export PATH=/bin
mount -t devtmpfs devtmpfs /dev
mount -t proc proc /proc
mount -t sysfs sys /sys
mount -t tracefs tracefs /trace
exec </dev/console >/dev/console 2>&1
trap 'echo "IO FAILURE"; poweroff -f' EXIT
case "$(cat /test)" in
    capacity) op=read; size=128 ;;
    *) read op size < /test ;;
esac
sample() {
    echo "IO SAMPLE $1 $(cut -d' ' -f1 /proc/uptime) $(awk '/^(MemFree|MemAvailable|Slab|PageTables):/ {print $2}' /proc/meminfo | xargs)"
}
cd /trace
echo 'p:diag/register_pages devm_memremap_pages' >> kprobe_events
echo 'p:diag/copy_data ovl_copy_up_file' >> kprobe_events
echo 'r:diag/cloned vfs_clone_file_range bytes=$retval:s64' >> kprobe_events
echo 'r:diag/spliced do_splice_direct bytes=$retval:s64' >> kprobe_events
echo 'r:diag/direct_io dax_iomap_rw bytes=$retval:s64' >> kprobe_events
echo 8192 > buffer_size_kb
echo 1 > events/diag/enable
echo 1 > tracing_on
echo
sample initial
for module in nd_btt nd_pmem nd_virtio virtio_pmem; do insmod /$module.ko; done
# Wait for asynchronous device discovery, without touching the target.
while [ ! -b /dev/pmem0 ]; do :; done
echo "IO DEVICE $(cat /sys/block/pmem0/size) $(cat /sys/block/pmem0/queue/dax)"
cat /sys/bus/nd/devices/region*/size
sample device
mount -t ext4 -o ro,noload,dax=always /dev/pmem0 /lower
if [ "$op" != read ]; then
    mount -t ext4 /dev/vda /upper
    mkdir /upper/fs /upper/work
    mount -t overlay overlay -o lowerdir=/lower,upperdir=/upper/fs,workdir=/upper/work,metacopy=off /merge
    /fixture buffer /input 4
    echo "IO METACOPY $(cat /sys/module/overlay/parameters/metacopy)"
fi
grep -E ' /(lower|upper|merge) ' /proc/self/mountinfo
sample mount
echo "IO START"
echo start >trace_marker
if [ "$op" = read ]; then
    /fixture read /lower/f128 128
else
    test ! -e /upper/fs/f$size
    /fixture "$op" /merge/f$size "$size" /input /upper/fs/f$size
fi
echo stop >trace_marker
sample after
echo "IO VERIFY"
if [ "$op" != read ] && [ "$size" = 64 ] && [ "$op" = page ]; then
    echo probe_begin >trace_marker
    /fixture probe /merge/f64 64
    echo probe_end >trace_marker
fi
if [ "$op" != read ]; then
    /fixture read /merge/f$size "$size"
    /fixture read /lower/f$size "$size"
    /fixture read /upper/fs/f$size "$size"
    stat -c 'IO BLOCKS %b %s %a' /upper/fs/f$size
fi
echo 0 > tracing_on
echo "IO TRACE"
grep -E 'register_pages:|copy_data:|cloned:|spliced:|direct_io:|tracing_mark_write:' trace
cat kprobe_profile
grep -E 'overrun|dropped' per_cpu/cpu*/stats
echo "IO END"
if [ "$op" != read ]; then umount /merge; umount /upper; fi
umount /lower
trap - EXIT
echo "IO SUCCESS"
poweroff -f
