from pathlib import Path
import sys
import json
ROOT=Path('/mnt/IDAX_sandbox')
sys.path[:0]=[str(ROOT/'tests'),str(ROOT/'scripts')]
import p3
from audit import live
audits=[];original=p3.complete_chain
def complete_chain(*args,**kwargs):
    result=original(*args,**kwargs);audits.append(live());return result
p3.complete_chain=complete_chain
p3.main()
path=ROOT/'results/p3.json';report=json.loads(path.read_text());report['broker_audits']=audits
assert audits and report['passed'];path.write_text(json.dumps(report,indent=2)+'\n')
