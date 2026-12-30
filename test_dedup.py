"""Target identity and repair observations, independent of a running project."""
from dataclasses import replace
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from core import dedup, independence
from core.models import Candidate


class DedupTest(unittest.TestCase):
    def setUp(self):
        self.row = Candidate(seed_id='a', repository='shop', code_node_id=2, method_name='save',
                             business_rules=[dict(id=3, text='flag 默认关闭')], error_mechanism='default',
                             trigger_condition=False, root_cause='保存偏差')

    def test_different_seeds_same_target(self):
        b = replace(self.row, seed_id='b', parent_id='p', round=3)
        self.assertNotEqual(self.row.candidate_id, b.candidate_id)
        self.assertEqual(dedup.identity(self.row), dedup.identity(b))

    def test_identity_dimensions(self):
        rows = [self.row, replace(self.row, repository='other'), replace(self.row, code_node_id=4),
                replace(self.row, trigger_condition=0), replace(self.row, trigger_condition=None),
                replace(self.row, error_mechanism='write'), replace(self.row, business_rules=[dict(id=5)])]
        self.assertEqual(len({dedup.identity(r) for r in rows}), len(rows))
        self.assertNotEqual(dedup.identity(self.row, 'v1'), dedup.identity(self.row, 'v2'))

    def test_route_copies_do_not_split_target_identity(self):
        target = dict(id=3, text='flag 默认关闭', direct=True, scope='编辑')
        row = replace(self.row, fusion={'snapshot': 'v1'}, business_rules=[target])
        extra = dict(id=3, text='flag 默认关闭')
        self.assertEqual(dedup.identity(row), dedup.identity(replace(row, business_rules=[target, extra])))
        self.assertNotEqual(dedup.identity(row), dedup.identity(replace(row, business_rules=[dict(target, scope='新增')])))

    def test_unknown_scope_not_wildcard(self):
        a, b = [Candidate(code_node_id=4, graph_paths={'F1': [{'steps': [{'edge_index': k}]}]}) for k in (2, 3)]
        self.assertNotEqual(dedup.identity(a), dedup.identity(b))

    def test_description_is_not_a_root_key(self):
        groups = dedup.group_roots([self.row, replace(self.row, code_node_id=4)])
        self.assertEqual(len(groups), 2)
        self.assertTrue(all(r.attribution_status == 'UNRESOLVED' for r in groups))

    def test_shared_point_is_only_a_hypothesis(self):
        a = replace(self.row, fix_point='Service.java:24')
        groups = dedup.group_roots([a, replace(a, code_node_id=4)])
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0].affected_entries, [2, 4])
        self.assertEqual(groups[0].attribution_status, 'POSSIBLE_SHARED')
        self.assertIsNone(groups[0].independent_fix)

    def test_separate_locations_and_conditions(self):
        a = replace(self.row, fix_point='Service.java:24')
        self.assertEqual(len(dedup.group_roots([a, replace(a, trigger_condition=0),
                                               replace(a, code_node_id=4, fix_point='Service.java:28')])), 3)


class IndependenceTest(unittest.TestCase):
    def setUp(self):
        expected = dict(seed=False, entry=False, independent=0, ok=True)
        baseline = dict(seed=True, entry=True, independent=1, ok=True)
        self.obs = dict(seed='seed', expected=expected, baseline=baseline, combined=expected.copy(), controls=['ok'],
                        repairs={'core': dict(expected, independent=1), 'local': dict(baseline, independent=0)})

    def unresolved(self):
        answer = independence.classify(**self.obs)
        self.assertEqual(answer['verdict'], 'UNRESOLVED')
        self.assertTrue(answer['reason'])

    def test_shared_and_independent(self):
        result = independence.classify(**self.obs)
        self.assertEqual(result['verdict'], 'behavior_only')
        self.assertEqual(result['seed_fix'], 'core')
        self.assertEqual(result['same_fix'], ['entry'])
        self.assertEqual(result['independent_repairs'], {'local': ['independent']})

    def test_missing_observation(self):
        del self.obs['repairs']['local']['ok']
        self.unresolved()

    def test_missing_controls(self):
        del self.obs['controls']
        self.unresolved()

    def test_regression(self):
        self.obs['repairs']['core']['ok'] = False
        self.unresolved()

    def test_ambiguous(self):
        self.obs['repairs']['local']['seed'] = False
        self.unresolved()

    def test_interacting(self):
        self.obs['repairs']['core']['independent'] = 2
        self.unresolved()

    def test_combined_only(self):
        self.obs['repairs']['core']['entry'] = True
        self.unresolved()

    def test_boolean_and_integer(self):
        self.obs['combined']['independent'] = False
        self.unresolved()

    def test_json_null_is_an_explicit_result(self):
        for row in (self.obs['combined'], self.obs['expected'], self.obs['repairs']['local']):
            row['independent'] = None
        self.assertEqual(independence.classify(**self.obs)['verdict'], 'behavior_only')


if __name__ == '__main__':
    unittest.main()
