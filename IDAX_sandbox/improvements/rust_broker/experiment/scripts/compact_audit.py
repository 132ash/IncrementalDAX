from support import ROOT
from audit import live
import compact
import json
audits=[];original=compact.complete_chain
def complete_chain(*args,**kwargs):
    result=original(*args,**kwargs);audits.append(live());return result
compact.complete_chain=complete_chain
compact.correctness()
path=ROOT/'results/p4.json';report=json.loads(path.read_text());report['broker_audits']=audits
assert audits and report['passed'];path.write_text(json.dumps(report,indent=2)+'\n')
