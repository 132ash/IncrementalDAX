from support import *
settings('rust',os.environ.get('IDAX_BENCH_COMBINED','on'));instrument_processes()
from compact import generations
select_task('xarray-6992')
Path('/sys/fs/cgroup/cgroup.subtree_control').write_text('+memory +cpu +pids')
root=ROOT/'results/runs'/('b3-generations-'+time.strftime('%Y%m%d-%H%M%S',time.gmtime()));root.mkdir(parents=True)
report=dict(phase='B3-generations',passed=False,run=str(root.relative_to(ROOT)),runs=[])
try:
    warm=root/'warm';warm.mkdir();p4.warm('idax',warm)
    for number in (1,2):
        p4.clear_owned_snapshots();os.sync();Path('/proc/sys/vm/drop_caches').write_text('3')
        output=root/f'r{number}-compact';output.mkdir()
        row=generations(output,number,'compact',24)
        row['raw_directory']=str(output.relative_to(ROOT))
        report['runs'].append(row);save(root/'result.json',report)
    report['passed']=all(r['passed'] for r in report['runs'])
finally:save(root/'result.json',report);save(ROOT/'results/p4.json',report)
