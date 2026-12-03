"""Stage decisions from paired absolute costs and relative changes."""
from statistics import median


def floor(metric):
    """All time values in the reports use milliseconds."""
    if not (metric.endswith('_ms') or metric.endswith('/ms')):return 0.0
    if metric in ('total_ms','wall_ms','task_ms','cpu_ms','work_cpu_ms','observed_interval_ms',
                  'observed_interval_cpu_ms') or metric.endswith(('total_cpu_ms','cgroup_cpu_ms')):
        return 0.0
    stages=('startup','checkpoint','save','pause','restore','ready','contiguous','operation')
    return 20.0 if any(word in metric for word in stages) and 'cpu' not in metric else 10.0


def classify(metric, baseline, candidate):
    if not baseline or len(baseline)!=len(candidate):raise ValueError('paired metric coverage')
    deltas=[c-b for b,c in zip(baseline,candidate)]
    limits=[max(floor(metric),b*.05) for b in baseline]
    excess=[d-l for d,l in zip(deltas,limits)]
    if all(d<=0 for d in deltas):status='pass'
    elif not any(e>0 for e in excess):status='small-difference'
    elif len(deltas)==1:status='pending'
    elif all(d>0 for d in deltas) and median(excess)>0:status='regression'
    elif min(deltas)<=0:status='mixed'
    else:status='small-difference'
    return dict(status=status,median_delta=median(deltas),thresholds=limits,
        median_excess=median(excess),rule='20261202-5pct-20ms-stage-10ms-action')
