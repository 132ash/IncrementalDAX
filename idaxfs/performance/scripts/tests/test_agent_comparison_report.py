import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from agent_comparison_report import summarize, trend_metrics


class ComparisonAccounting(unittest.TestCase):
    def test_unpaired_outlier_never_changes_comparison(self):
        def row(batch, variant, value):
            return dict(group='task',batch=batch,pair=1,variant=variant,
                        path=f'{batch}/{variant}',values={'time':value})
        rows=[row('a','c1',2),row('a','overlaybd',4),row('b','c1',1000),
              row('c','overlaybd',1)]
        groups, omitted=summarize(rows)
        metric=groups['task']['metrics']['time']
        self.assertEqual((metric['n'],metric['idax_median'],metric['overlaybd_median'],
                          metric['paired_ratio']),(1,2,4,.5))
        self.assertEqual(set(omitted),{'b/c1','c/overlaybd'})

    def test_integral_clips_to_execution_boundaries(self):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'sample.json'
            # Linear 0 -> 4 GiB over 4 seconds; [1,3] has mean 2 GiB.
            points=[dict(ns=n*10**9,current=n*2**30) for n in range(5)]
            path.with_name('sample-trend.jsonl').write_text(
                ''.join(json.dumps(p)+'\n' for p in points))
            result=trend_metrics(path,10**9,3*10**9)
            self.assertEqual(result['cgroup_gib_seconds'],4)


if __name__=='__main__':unittest.main()
