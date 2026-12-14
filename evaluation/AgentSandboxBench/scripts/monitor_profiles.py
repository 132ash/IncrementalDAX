"""One observation policy for all new workload, rollout and matrix entrypoints."""
import argparse
import json
from pathlib import Path
import shutil
import time
import re

PROFILES = ('off','light','calibrated','audit')
MILESTONES = ('after_setup_ckpt','after_fork_ready','before_final_retire','all_done')
AUDIT_FILES = ('capture-timing.json','ram-export.json','native-gc-trace.jsonl')


def is_milestone(label):
    return label in MILESTONES or bool(re.fullmatch(r'after_generation_(?:[1-9]|1[0-2])',label))


def add_monitor_argument(parser):
    parser.add_argument('--monitor-profile', choices=PROFILES, default='calibrated')


class MonitorPolicy:
    def __init__(self, profile='calibrated', *, calibrate=None, audit=None):
        if profile not in PROFILES:raise ValueError('unknown monitor profile')
        self.profile, self.calibrate, self.audit = profile, calibrate, audit
        self.records = []; self.seen = set()

    def milestone(self, label, *, group_id=None, branch_id=None, generation=None):
        key = (group_id, branch_id, generation, label)
        if self.profile in ('off','light') or not is_milestone(label) or key in self.seen:return None
        if self.calibrate is None:raise RuntimeError('calibrated profile requires a PFN collector')
        self.seen.add(key); started=time.monotonic_ns()
        value=self.calibrate(label)
        receipt=dict(label=label, group_id=group_id, branch_id=branch_id, generation=generation, calibration=value, monitor_pause_ns=time.monotonic_ns()-started)
        if self.profile=='audit':
            if self.audit is None:raise RuntimeError('audit profile requires artifact and page-evidence collector')
            receipt['audit']=self.audit(label)
        self.records.append(receipt)
        return receipt

    @property
    def monitor_pause_ns(self):
        return sum(r['monitor_pause_ns'] for r in self.records)


def collect_audit(root, output, *, page_evidence):
    """Copy only explicitly owned runtime artifacts; preserve absence as evidence."""
    root, output = Path(root).resolve(), Path(output)
    output.mkdir(parents=True,exist_ok=True)
    files = []
    for name in AUDIT_FILES:
        for source in sorted(root.rglob(name)):
            if not source.resolve().is_relative_to(root):raise ValueError('audit source escapes owned root')
            target = output/source.relative_to(root);target.parent.mkdir(parents=True,exist_ok=True)
            shutil.copy2(source,target);files.append(str(source.relative_to(root)))
    if page_evidence is None:raise ValueError('audit requires offset/GPA/HVA/PFN evidence')
    result=dict(files=files, missing=[n for n in AUDIT_FILES if not any(Path(f).name==n for f in files)],
                page_evidence=page_evidence)
    (output/'audit.json').write_text(json.dumps(result,indent=2)+'\n')
    return result
