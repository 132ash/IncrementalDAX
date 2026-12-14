import sys
import unittest
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
from think_time import ThinkTimeInjector,TimeLedger


class ThinkTests(unittest.TestCase):
    def test_seed_is_independent_of_backend_and_arrival_order(self):
        policy='lognormal:median=4,sigma=0.4,seed=17'
        a,b=ThinkTimeInjector(policy),ThinkTimeInjector(policy)
        expected={k:a.delay_ns(k) for k in range(20)}
        self.assertEqual(expected,{k:b.delay_ns(k) for k in reversed(range(20))})
        self.assertTrue(all(v%1000000==0 for v in expected.values()))
        self.assertEqual(ThinkTimeInjector('fixed:4').delay_ns(0),4*10**9)
        self.assertEqual(ThinkTimeInjector('trace_recorded').delay_ns(0,recorded_ns=123),123)
        for invalid in ('fixed:-1','fixed:nan','lognormal:median=0,sigma=1,seed=1'):
            with self.assertRaises(ValueError):ThinkTimeInjector(invalid)

    def test_accounts_add_and_reject_unknown_scope(self):
        ledger=TimeLedger()
        for category,n in zip(('tool_wall_ns','think_time_ns','lifecycle_ns','monitor_pause_ns'),(1,2,3,4)):ledger.add(category,n)
        self.assertEqual(ledger.summary()['accounted_ns'],10)
        with self.assertRaises(ValueError):ledger.add('total',10)
