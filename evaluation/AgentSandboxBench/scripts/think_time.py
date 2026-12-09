"""Schedule-independent LLM waits and explicitly separated execution accounts."""
import asyncio
import hashlib
import math
import random
from dataclasses import dataclass, field


class ThinkTimeInjector:
    def __init__(self, policy='none'):
        self.policy=policy;self.kind=policy.split(':',1)[0];self.options={}
        if self.kind=='fixed':
            self.options['seconds']=float(policy.split(':',1)[1])
        elif self.kind=='lognormal':
            fields=dict(p.split('=',1) for p in policy.split(':',1)[1].split(','))
            if set(fields)!={'median','sigma','seed'}:raise ValueError('lognormal requires median,sigma,seed')
            self.options=dict(median=float(fields['median']),sigma=float(fields['sigma']),seed=int(fields['seed']))
            if self.options['median']<=0:raise ValueError('median must be positive')
        elif policy not in ('none','trace_recorded'):raise ValueError('unknown think-time policy')
        if any(not math.isfinite(v) or v<0 for k,v in self.options.items() if k!='seed'):
            raise ValueError('think time must be finite and nonnegative')

    def delay_ns(self, key, *, recorded_ns=None):
        if self.kind=='none':return 0
        if self.kind=='fixed':seconds=self.options['seconds']
        elif self.kind=='trace_recorded':
            if type(recorded_ns) is not int or recorded_ns<0:raise ValueError('recorded LLM response duration required')
            return recorded_ns
        else:
            seed=hashlib.sha256((str(self.options['seed'])+'\0'+str(key)).encode()).digest()
            seconds=random.Random(seed).lognormvariate(math.log(self.options['median']),self.options['sigma'])
        if not math.isfinite(seconds):raise ValueError('think-time overflow')
        # Millisecond quantization is reproducible across backend scheduling orders.
        return round(seconds*1000)*1000000

    async def wait(self, key, *, recorded_ns=None, sleep=asyncio.sleep):
        duration=self.delay_ns(key,recorded_ns=recorded_ns)
        if duration:await sleep(duration/1e9)
        return duration


@dataclass
class TimeLedger:
    tool_wall_ns: int = 0
    think_time_ns: int = 0
    lifecycle_ns: int = 0
    monitor_pause_ns: int = 0
    events: list = field(default_factory=list)

    def add(self, category, duration_ns, **metadata):
        if category not in ('tool_wall_ns','think_time_ns','lifecycle_ns','monitor_pause_ns'):
            raise ValueError('unknown time account')
        if type(duration_ns) is not int or duration_ns<0:raise ValueError('invalid duration')
        setattr(self,category,getattr(self,category)+duration_ns)
        self.events.append(dict(category=category,duration_ns=duration_ns,**metadata))

    def summary(self):
        fields={key:getattr(self,key) for key in ('tool_wall_ns','think_time_ns','lifecycle_ns','monitor_pause_ns')}
        return dict(**fields,accounted_ns=sum(fields.values()),
                    scope='sum of per-operation durations; parallel operation sums are not elapsed makespan')
