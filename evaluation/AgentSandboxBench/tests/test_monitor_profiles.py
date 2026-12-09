import sys
import unittest
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
from monitor_profiles import MonitorPolicy


class MonitorTests(unittest.TestCase):
    def test_profiles_and_deduplicated_milestones(self):
        calls=[]
        def sample(label):calls.append(label);return {'pfn':4096}
        light=MonitorPolicy('light',calibrate=sample)
        light.milestone('all_done');self.assertEqual(calls,[])
        calibrated=MonitorPolicy(calibrate=sample)
        for label in ('step','after_fork_ready','after_fork_ready','all_done'):calibrated.milestone(label)
        self.assertEqual(calls,['after_fork_ready','all_done'])
        audit=MonitorPolicy('audit',calibrate=sample,audit=lambda label:dict(label=label))
        self.assertEqual(audit.milestone('all_done')['audit']['label'],'all_done')
        with self.assertRaises(RuntimeError):MonitorPolicy().milestone('all_done')
