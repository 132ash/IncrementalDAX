import unittest
from lightweight_verdict import classify


class VerdictTests(unittest.TestCase):
    def test_small_tool_difference_does_not_require_confirmation(self):
        self.assertEqual(classify('child/early_1/first_ms',[416,420],[417.1,421.1])['status'],'small-difference')

    def test_stage_uses_twenty_ms_and_action_uses_ten(self):
        self.assertEqual(classify('checkpoint_ms',[100],[115])['status'],'small-difference')
        self.assertEqual(classify('cold_ms',[100],[115])['status'],'pending')

    def test_two_consistent_large_increases_are_regression(self):
        self.assertEqual(classify('pfn_mib',[100,110],[108,119])['status'],'regression')
        self.assertEqual(classify('cpu_ms',[100,110],[108,119])['status'],'regression')

    def test_conflicting_pairs_keep_mixed_result(self):
        self.assertEqual(classify('total_ms',[100,100],[90,120])['status'],'mixed')

    def test_pair_thresholds_apply_to_each_actual_baseline(self):
        value=classify('cold_ms',[100,1000],[111,1030])
        self.assertEqual(value['thresholds'],[10,50])
        self.assertEqual(value['status'],'small-difference')
