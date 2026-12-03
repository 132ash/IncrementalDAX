import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from rl_rollout import ROLES, schedule_counts, selected_manifest, split_prefix

FIXTURES = Path(__file__).resolve().parents[2]/'fixtures/rl-rollout'


class RealRolloutSchedule(unittest.TestCase):
    def test_four_paths_preserve_commands_and_branch_counts(self):
        roles = ['backbone', 'early_1', 'early_2', 'late_1']
        for path in FIXTURES.glob('*.json'):
            original = json.loads(path.read_text())
            selected = selected_manifest(original, 4)
            self.assertEqual(list(selected['rollouts']), roles)
            self.assertEqual(selected['segments'], original['segments'])
            leaves = {}
            def walk(group, offset, prefix):
                common, offset, children = split_prefix(selected['rollouts'], group, offset)
                if not children:
                    leaves[group[0]] = prefix + common
                for child in children:
                    walk(child, offset, prefix + common)
            walk(roles, 0, [])
            self.assertEqual(leaves, selected['rollouts'])
            for strategy in ['grpo', 'bpo', 'tvcache-parallel']:
                counts = schedule_counts(selected, strategy)
                self.assertEqual(counts['leaves'], 4)
                self.assertEqual(counts['restores'], 0 if strategy == 'grpo' else 3)
                if strategy == 'bpo':
                    self.assertEqual(counts['saves'], 2)

    def test_tree_preserves_every_original_logical_path(self):
        for path in FIXTURES.glob('*.json'):
            manifest = json.loads(path.read_text())
            paths = manifest['rollouts']
            leaves = {}
            def visit(roles, offset, inherited):
                common, offset, groups = split_prefix(paths, roles, offset)
                state = inherited+common
                if not groups:
                    leaves[roles[0]] = state
                for group in groups:
                    visit(group, offset, list(state))
            visit(ROLES, 0, [])
            self.assertEqual(leaves, paths, path.name)

    def test_frozen_exp3_work_counts_and_real_divergences(self):
        expected = {'prettier-6604': [(35,189,0),(17,84,2),(13,68,4)],
                    'sphinx-7590': [(35,230,0),(17,104,2),(17,104,2)],
                    'xarray-6992': [(35,230,0),(17,104,2),(17,104,2)]}
        self.assertEqual(len(list(FIXTURES.glob('*.json'))), 3)
        for task, counts in expected.items():
            manifest = json.loads((FIXTURES/(task+'.json')).read_text())
            for strategy, target in zip(['grpo','bpo','tvcache'], counts):
                actual = schedule_counts(manifest,strategy)
                self.assertEqual(tuple(actual[k] for k in ['segments','actions','saves']), target)
                self.assertEqual(actual['restores'],0 if strategy=='grpo' else 6)
            self.assertEqual(schedule_counts(manifest,'tvcache-parallel'),schedule_counts(manifest,'tvcache'))

    def test_parallel_subtrees_have_distinct_stable_vm_slots(self):
        for path in FIXTURES.glob('*.json'):
            paths = json.loads(path.read_text())['rollouts']
            reserved = {0}
            leaves = {}
            def visit(roles, offset, slot):
                _, offset, groups = split_prefix(paths,roles,offset)
                if not groups:
                    leaves[roles[0]] = slot
                    return
                slots = [slot]
                for group in groups[1:]:
                    child_slot = ROLES.index(group[0])
                    self.assertNotIn(child_slot,reserved)
                    reserved.add(child_slot)
                    slots.append(child_slot)
                for group, child_slot in zip(groups, slots):
                    visit(group,offset,child_slot)
            visit(ROLES,0,0)
            self.assertEqual(leaves,{r:i for i,r in enumerate(ROLES)})


if __name__ == '__main__':
    unittest.main()
