"""Exercise actual static verification; no injected verification states."""
from pathlib import Path
import json
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
from compare_fission import fixture
from compare_strategies import edge, labelled
from core import fission, pipeline, source_analysis, verification
from core.models import Candidate


class FissionTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.f, _ = fixture(self.root, 'chain')

    def execute(self, rounds=3, **overrides):
        self.f.prepare()
        args = SimpleNamespace(**{**vars(self.f.args), 'fission_rounds': rounds, **overrides})
        self.text, self.summary, groups = pipeline.run(args, return_groups=True)
        self.all = [r for items in groups.values() for _, _, r in items]
        self.rows = {r.code_node_id: r for r in self.all}
        self.trace = self.summary['fission']
        self.turns = self.trace['rounds']
        return self.rows

    def test_second_round_only(self):
        self.assertNotIn(3, self.execute(1))
        self.assertEqual(self.execute(2)[3].round, 2)
        self.assertNotIn(4, self.rows)
        self.assertEqual(self.trace['stop'], 'max_rounds')

    def test_real_static_gate(self):
        r = self.execute()[2]
        self.assertEqual((r.evidence_level.value, r.verification_status.value), ('E2', 'STATIC_CHECKED'))
        self.assertTrue(fission.eligible(r, 'exploratory'))
        self.assertFalse(fission.eligible(r, 'confirmed'))
        self.assertEqual(self.rows[4].verification_history[0].round, 3)
        self.assertEqual(self.trace['formal_rounds'], 0)
        self.assertEqual(self.trace['confirmed_bugs'], 0)
        self.assertTrue(all(r.classification.value == 'LEAD' for r in self.all))
        self.assertIn('静态探索：第 3 轮', self.text)
        self.assertIn('已确认新增 Bug 0', self.text)

    def test_confirmed_stops(self):
        self.execute(fission_mode='confirmed')
        self.assertEqual(len(self.turns), 1)
        self.assertEqual(self.trace['stop'], 'no_eligible_seed')
        self.assertNotIn(3, self.rows)

    def test_target_scope(self):
        rows = self.execute()
        self.assertEqual(self.turns[1]['inputs'][rows[2].cross_id]['rules'], [102])
        self.assertEqual(self.turns[2]['inputs'][rows[3].cross_id]['rules'], [103])
        self.assertEqual(rows[4].verification_history[0].static_analysis['context']['anchors'], [3])

    def test_diamond_one_verification(self):
        self.f, _ = fixture(self.root, 'diamond')
        with patch.object(verification, '_verify', wraps=verification._verify) as check:
            rows = self.execute()
        d = rows[4]
        self.assertEqual(set(d.parent_ids), {rows[2].cross_id, rows[3].cross_id})
        self.assertEqual({p['nodes'][0] for p in d.graph_paths['F5']}, {2, 3})
        self.assertEqual(sum(r.cross_id == d.cross_id for r in self.all), 1)
        self.assertEqual(len([e for e in d.evidence if e.source == 'prd_graph']), 1)
        self.assertEqual(len(d.verification_history), 1)
        self.assertEqual(d.verification_history[0].static_analysis['context']['anchors'], [2, 3])
        self.assertEqual(sum(c.args[1].code_node_id == 4 for c in check.call_args_list), 1)
        self.assertEqual(self.trace['stop'], 'all_processed')
        self.assertEqual(self.turns[-1]['new'], [])
        self.assertEqual(Candidate.from_json(d.to_json()), d)

    def test_cycle_keeps_provenance(self):
        self.f.relations.append(edge(103, 101, 'REQUIRES'))
        rows = self.execute()
        self.assertNotIn(1, rows)
        self.assertEqual(len(rows), len(self.all))
        self.assertTrue(any(kind == 'cycle' for t in self.turns for p, c, kind in t['links']))
        self.assertIn(rows[3].cross_id, rows[2].parent_ids)
        self.assertEqual(len(rows[2].verification_history), 1)
        self.assertEqual(rows[2].verification_history[0].static_analysis['context']['anchors'], [1])

    def test_return_to_seed_distinct_condition(self):
        self.f.seed['trigger_condition'] = False
        self.f.links[0]['properties']['trigger_condition'] = 0
        r = self.execute(2)[1]
        self.assertIs(type(r.trigger_condition), int)
        self.assertEqual(r.round, 2)
        self.f.links[0]['properties']['trigger_condition'] = False
        self.assertNotIn(1, self.execute(2))

    def test_off_preserves_batch_identity(self):
        first = self.execute(1)[2].cross_id
        off = self.execute(1, fission_mode='confirmed', verify='off')[2]
        self.assertEqual(first, off.cross_id)
        self.assertFalse(off.verification_history)
        self.f.links[1]['properties']['scope'] = '改版后'
        self.assertNotEqual(first, self.execute(1, fission_mode='confirmed', verify='off')[2].cross_id)

    def test_repeatable_session(self):
        self.execute()
        before = self.text, self.summary
        self.execute()
        self.assertEqual(before, (self.text, self.summary))

    def test_unresolved_anchor(self):
        self.f.seed.pop('confirmed_anchors')
        self.f.seed['title'] = '不存在的入口'
        self.execute()
        self.assertEqual(self.trace['stop'], 'unresolved_anchor')
        self.assertEqual(self.turns, [])

    def test_empty_graph_round(self):
        self.f.relations.clear()
        self.f.methods.pop()
        self.execute()
        self.assertEqual(self.trace['stop'], 'no_new_candidates')
        self.assertEqual(self.trace['used'], 0)

    def test_global_budget(self):
        self.execute(max_total_candidates=1)
        self.assertEqual(self.trace['used'], 1)
        self.assertEqual(self.trace['stop'], 'global_budget')
        self.assertEqual(len(self.all), 1)

    def test_supplemental_budget(self):
        self.f, _ = fixture(self.root, 'mixed')
        self.execute(max_total_candidates=4)
        self.assertEqual(self.trace['used'], 4)
        self.assertEqual(self.turns[-1]['clipped']['global'], 2)
        self.assertIn(4, self.rows)

    def test_shared_top_m(self):
        self.f, _ = fixture(self.root, 'diamond')
        for i, parent in ((5, 2), (6, 3), (8, 2), (9, 3)):
            self.f.method(i, 'target'+str(i))
            self.f.rule(100+i, '目标'+str(i), i)
            self.f.relations.append(edge(100+parent, 100+i, 'REQUIRES'))
        self.execute(2, top_m=2)
        self.assertEqual(len(self.turns[1]['inputs']), 2)
        self.assertEqual(self.turns[1]['selected'], 2)
        self.assertGreater(self.turns[1]['recalled'], 2)

    def test_children_limit(self):
        self.f, _ = fixture(self.root, 'diamond')
        self.execute(max_children=1)
        self.assertEqual(len(self.turns[1]['inputs']), 1)
        self.assertEqual(self.turns[0]['clipped']['children'], 1)

    def test_mixed_roots(self):
        self.f, _ = fixture(self.root, 'mixed')
        rows = self.execute()
        shared = [r for r in self.trace['roots'] if r['attribution_status'] == 'POSSIBLE_SHARED']
        self.assertEqual(len(shared), 1)
        self.assertEqual(shared[0]['affected_entries'], [2, 5, 6])
        self.assertNotIn(rows[3].cross_id, shared[0]['affected_candidates'])
        self.assertTrue(rows[5].call_chain_regression)
        self.assertEqual(self.trace['root_groups'], len(self.trace['roots']))
        self.assertEqual(self.trace['confirmed_independent'], 0)
        self.assertIn('已确认独立根因 0', self.text)
        self.assertEqual(self.trace['duplicate_entries'], 0)
        self.assertEqual(self.trace['confirmed_bugs'], 0)

    def test_missing_source(self):
        self.execute(source_root=None)
        self.assertEqual(self.trace['stop'], 'insufficient_evidence')
        self.assertFalse(any(fission.eligible(r, 'exploratory') for r in self.all))

    def test_test_target(self):
        self.f.methods[1]['properties']['path'] = 'shop/tests/FlowTest.java'
        file = self.root / 'shop/tests/FlowTest.java'
        file.parent.mkdir()
        (self.root/'shop/M2.java').rename(file)
        self.f.links[1]['properties']['evidence']['path'] = 'shop/tests/FlowTest.java'
        r = self.execute()[2]
        self.assertEqual(r.evidence_level.value, 'E2')
        self.assertFalse(fission.eligible(r, 'exploratory'))

    def test_conflicting_evidence_prevents_expansion(self):
        props = self.f.links[1]['properties']
        text = 'amber 默认开启'
        self.f.rule(105, text, 2, **dict(props, prd_node_id=105,
                    evidence=dict(props['evidence'], text=text, prd_line=105)))
        r = self.execute()[2]
        self.assertFalse(fission.eligible(r, 'exploratory'))
        self.assertTrue(any('冲突' in g for g in r.verification_history[-1].static_analysis['gaps']))
        self.assertEqual(len(self.turns), 1)

    def test_name_only_with_checked_contract(self):
        self.f.relations.clear()
        self.f.method(8, 'submitOrderEdit', 'return amber == null ? true : amber;', param='Boolean amber')
        props = self.f.links[1]['properties']
        self.f.rule(108, 'amber 默认关闭', 8, **dict(props, prd_node_id=108, code_node_id=8,
                    evidence=dict(props['evidence'], path='shop/M8.java', prd_line=108)))
        r = self.execute()[8]
        self.assertEqual(r.evidence_level.value, 'E2')
        self.assertFalse(fission.eligible(r, 'exploratory'))
        self.assertEqual(len(self.turns), 1)

    def test_pending_only(self):
        self.f.relations[0]['properties']['review_status'] = 'pending'
        self.execute()
        self.assertEqual(len(self.turns), 1)
        self.assertNotIn(3, self.rows)

    def test_only_call(self):
        self.f.relations.clear()
        self.f.code.append(edge(1, 2, 'CALLS'))
        r = self.execute()[2]
        self.assertTrue(r.call_chain_regression)
        self.assertFalse(fission.eligible(r, 'exploratory'))

    def test_control_not_expanded(self):
        text = '本条款不适用于方法 revise'
        self.f.docs[1]['properties']['source_text'] = text
        self.f.links[1]['properties']['evidence']['text'] = text
        self.f.methods.pop()
        r = self.execute()[2]
        self.assertEqual(r.classification.value, 'CONTROL')
        self.assertFalse(fission.eligible(r, 'exploratory'))
        self.assertEqual(self.trace['stop'], 'all_excluded')

    def test_no_context_reuse(self):
        self.f.links[1]['properties']['trigger_condition'] = False
        link = self.f.links[1]
        self.f.links.append(dict(link, properties=dict(link['properties'], trigger_condition=0)))
        self.execute(1)
        records = [r.verification_history[0] for r in self.all if r.code_node_id == 2]
        self.assertEqual(len({r.static_analysis['context']['target'] for r in records}), 2)
        self.assertEqual(len({r.static_analysis['findings'][0]['edge'] for r in records}), 2)

    def test_analysis_cache(self):
        with patch.object(source_analysis, 'analyze', wraps=source_analysis.analyze) as analyze:
            self.execute()
        ids = [c.args[0]['id'] for c in analyze.call_args_list]
        self.assertEqual(len(ids), len(set(ids)))

    def test_no_session_default(self):
        f = labelled(self.root)
        text, summary = pipeline.run(f.args)
        self.assertNotIn('fission', summary)
        self.assertNotIn('裂变追踪', text)
        self.assertEqual(summary['shortlist'], pipeline.run(SimpleNamespace(**vars(f.args), fission_rounds=1))[1]['shortlist'])

    def test_invalid_options(self):
        for options in [dict(strategy='legacy'), dict(verify='off'), dict(max_children=0),
                        dict(max_total_candidates=-1), dict(fission_mode='wrong')]:
            with self.subTest(options=options), self.assertRaises(ValueError):
                self.execute(**options)
        with self.assertRaises(ValueError):
            self.execute(4)

    def test_cli(self):
        out = self.root/'result'
        cmd = [sys.executable, '-IB', ROOT/'skill.py', '--bug', self.f.args.bug, '--graphs', self.root,
               '--source-root', self.root, '--out', out, '--fission-rounds', '3', '--fission-mode', 'exploratory',
               '--feature-depth', '1']
        rejected = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
        self.assertNotEqual(rejected.returncode, 0)
        self.assertIn('--strategy fusion', rejected.stderr)
        self.assertFalse(out.exists())
        run = subprocess.run([*cmd, '--strategy', 'fusion'], capture_output=True, text=True, timeout=15)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(len(json.loads(run.stdout)['fission']['rounds']), 3)
        self.assertEqual(list(out.iterdir()), [out/'RD方案.md'])


if __name__ == '__main__':
    unittest.main()
