"""Offline strategy integration tests, including the shared labelled fixture."""
from dataclasses import replace
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
from compare_strategies import Fixture, edge, labelled, measure, node
from core import fusion, pipeline, source_analysis
from core.graph import Graph
from core.models import Candidate


class FusionTest(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory(prefix='fusion 三图 ')
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.f = labelled(self.root)

    def run_case(self, source=False, **options):
        self.f.prepare()
        args = SimpleNamespace(**{**vars(self.f.args), 'source_root': self.root if source else None, **options})
        self.text, self.info, groups = pipeline.run(args, return_groups=True)
        self.all = [row for group in groups.values() for _, _, row in group]
        self.rows = {row.code_node_id: row for row in self.all}
        self.ids = [i for i, _ in self.info['shortlist']]
        return self.rows

    def test_upstream(self):
        p = self.run_case()[4].graph_paths['F1'][0]
        self.assertEqual(p['nodes'], [1, 4])
        self.assertTrue(p['steps'][0]['reverse'])
        self.assertEqual(p['steps'][0]['arguments'], ['enabled'])

    def test_parallel_interface(self):
        self.assertEqual(self.run_case()[3].graph_paths['F2'][0]['nodes'], [1, 50, 3])

    def test_parallel_override(self):
        self.f.code += [edge(1, 2, 'OVERRIDES'), edge(15, 2, 'OVERRIDES')]
        self.assertEqual(self.run_case(top_m=20)[15].graph_paths['F2'][0]['nodes'], [1, 2, 15])

    def test_downstream(self):
        p = self.run_case()[5].graph_paths['F3'][0]
        self.assertFalse(p['steps'][0]['reverse'])
        self.assertTrue(self.rows[5].fusion['independent'])

    def test_same_rule(self):
        row = self.run_case()[2]
        self.assertEqual(row.graph_paths['F4'][0]['nodes'], [1, 101, 2])
        self.assertTrue(row.fusion['same_feature'])

    def test_related_rule(self):
        row = self.run_case()[10]
        hop = row.graph_paths['F5'][0]['steps'][1]
        self.assertTrue(hop['reverse'])
        self.assertEqual(hop['precondition'], '已审核')
        self.assertNotIn(101, [r['id'] for r in row.business_rules])

    def test_related_bridge(self):
        self.f.rule(106, '折扣限制', 15)
        self.f.docs.extend([node(107, 'Clause'), node(108, 'Clause')])
        self.f.relations.extend([edge(101, 107, 'HAS_CANDIDATE'), edge(108, 107, 'CONSTRAINS'),
                                 edge(106, 108, 'HAS_CANDIDATE')])
        self.assertEqual(self.run_case(top_m=20)[15].graph_paths['F5'][0]['hops'], 5)

    def test_acceptance(self):
        row = self.run_case()[8]
        self.assertIn('F6', row.recall_channels)
        self.assertNotIn('F5', row.recall_channels)

    def test_cross_repo_no_bonus(self):
        a, b = (self.run_case()[i] for i in (2, 7))
        self.assertEqual(a.score, b.score)
        self.assertIn('F7', b.recall_channels)
        self.assertNotIn('F7', b.graph_paths)
        self.assertEqual((b.repository, b.fusion['snapshot']), ('partner', 'release'))

    def test_multidimension(self):
        row = self.run_case()[4]
        self.assertTrue({'F1', 'F4', 'BUSINESS_FEATURE'} <= set(row.recall_channels))
        self.assertEqual(Candidate.from_json(row.to_json()), row)

    def test_cycle_and_clip(self):
        self.f.code.extend([edge(5, 1, 'CALLS'), edge(5, 4, 'CALLS')])
        for j in range(110, 123):
            self.f.rule(j, str(j), 1, 2)
        r = self.run_case(top_m=20)[2]
        self.assertEqual(len(r.graph_paths['F4']), fusion.MAX_PATHS)
        self.assertGreater(self.info['fusion']['clipped']['paths'], 0)
        self.assertNotIn(1, self.rows)

    def test_pending_lower(self):
        before = self.run_case()[3].score
        self.f.code[1]['properties']['review_status'] = 'pending'
        row = self.run_case(top_m=20)[3]
        self.assertLess(row.score, before)
        self.assertIn('待审', row.score_components['penalties'])

    def test_text_competes_before_limit(self):
        self.f = Fixture(self.root)
        self.f.seed.pop('confirmed_anchors')
        self.f.method(1, 'submitOrder')
        self.f.method(2, 'submitOrderLogs')
        self.f.method(3, 'verify')
        self.f.rule(100, '折扣上限', 3)
        self.f.rule(101, '普通入口', 1)
        self.run_case(top_m=1)
        self.assertEqual(self.ids, [3])
        self.assertIn('TEXT:PRD_RULE_LATERAL', self.rows[3].recall_channels)
        self.assertGreater(self.info['recalled'], 1)

    def test_source_contract(self):
        row = self.run_case(True)[11]
        self.assertTrue({'S1', 'S3', 'S4', 'S5'} <= set(row.recall_channels))
        self.assertFalse(set(row.graph_paths) & set(fusion.SOURCE))
        self.assertIn('源码补查', self.text)
        self.assertTrue(any(e.source == 'source_recall' and not e.checked for e in row.evidence))

    def test_source_only(self):
        self.f = Fixture(self.root)
        self.f.method(1, 'start', 'return true;', param='InvoiceDto a')
        self.f.method(2, 'finish', 'return false;', param='InvoiceDto b')
        self.f.rule(101, '录入', 1)
        self.assertNotIn(2, self.run_case())
        row = self.run_case(True)[2]
        self.assertEqual(row.graph_paths, {})
        self.assertIn('S3', row.recall_channels)
        self.assertEqual(row.verification_status.value, 'BLOCKED')

    def test_state_collection(self):
        self.f = Fixture(self.root)
        for i in (1, 2):
            self.f.method(i, 'op'+str(i), 'if (s == Stage.OPEN) return false; return lines.stream().distinct().toList().isEmpty();',
                          param='Stage s, List<OrderLine> lines')
        self.f.rule(101, '状态约束', 1)
        self.assertTrue({'S2', 'S6'} <= set(self.run_case(True)[2].recall_channels))

    def test_different_field_owner(self):
        r = self.run_case(True, top_m=20)[14]
        self.assertFalse(set(fusion.SOURCE).intersection(r.recall_channels))
        self.assertEqual(r.report_group.value, '弱关联线索')

    def test_local_write_is_not_business_field(self):
        self.f = Fixture(self.root)
        for i in (1, 2):
            self.f.method(i, 'op'+str(i), 'int subtotal = 0; return subtotal > 0;', param='OrderDto order')
        self.f.rule(101, '折扣限制', 1, 2)
        row = self.run_case(True)[2]
        self.assertIn('S3', row.recall_channels)
        self.assertNotIn('S1', row.recall_channels)

    def test_shared_cache(self):
        with patch.object(source_analysis, 'analyze', wraps=source_analysis.analyze) as analyze:
            self.run_case(True)
        ids = [call.args[0]['id'] for call in analyze.call_args_list]
        self.assertEqual(len(ids), len(set(ids)))

    def test_merged_evidence(self):
        row = self.run_case()[4]
        self.assertTrue({'F1', 'F4', 'prd_graph', 'BUSINESS_FEATURE'} <= {e.source for e in row.evidence})
        self.assertEqual(len(row.verification_history), 1)

    def test_duplicate_not_scored_twice(self):
        before = self.run_case()[2].score_components
        self.f.links.append(edge(101, 2, 'IMPLEMENTED_BY'))
        self.assertEqual(self.run_case()[2].score_components, before)

    def test_cross_repo_identity(self):
        rows = self.run_case()
        self.assertEqual(rows[2].method_name, rows[7].method_name)
        self.assertNotEqual(rows[2].candidate_id, rows[7].candidate_id)

    def test_distinct_conditions(self):
        self.f.links[1]['properties']['trigger_condition'] = False
        self.f.links.append(edge(101, 2, 'IMPLEMENTED_BY', trigger_condition=0))
        self.run_case(top_m=20)
        matches = [r for r in self.all if r.code_node_id == 2]
        self.assertEqual(len({r.candidate_id for r in matches}), 2)
        for r in matches:
            self.assertEqual(len(r.verification_history[0].static_analysis['findings']), 1)

    def test_report_does_not_borrow_another_condition(self):
        self.f.code[-1]['properties']['trigger_condition'] = 'outside'
        self.f.rule(106, '适用于另一个入口', 6, trigger_condition='inside')
        self.run_case()
        row = self.rows[6]
        self.assertEqual(row.trigger_condition, 'outside')
        self.assertFalse(row.business_rules)
        self.assertNotIn('适用于另一个入口', self.text)

    def test_independent_mechanism_needs_one_seed(self):
        g = Graph(dict(nodes=self.f.methods, relationships=self.f.code), {}, fusion=True)
        pool = fusion.Pool(g, dict(seed_id='a', anchors=[1, 7]))
        pool.offer('F1', g.path([1, 4], [3]))
        pool.source(1, 4, {'S3': ['OrderDto']}, [3])
        pool.source(7, 4, {'S4': ['boundary']}, [3])
        row = fusion.score(g, next(pool.rows()), set())
        self.assertTrue(row.call_chain_regression)
        self.assertFalse(row.fusion['independent'])

    def test_order_independent(self):
        g = Graph(dict(nodes=self.f.methods, relationships=self.f.code), {}, fusion=True)
        path = g.path([1, 4], [3])
        def merged(channels):
            pool = fusion.Pool(g, dict(seed_id='a', anchors=[1]))
            for c in channels:
                pool.offer(c, path)
            return fusion.score(g, next(pool.rows()), set())
        self.assertEqual(merged(['F1', 'call']), merged(['call', 'F1']))
        self.assertEqual(merged(['F1']).score, merged(['call', 'F1']).score)

    def test_source_first(self):
        g = Graph(dict(nodes=self.f.methods, relationships=self.f.code), {}, fusion=True)
        def merge(first):
            pool = fusion.Pool(g, dict(seed_id='a', anchors=[1]))
            paths = [lambda: pool.offer('F1', g.path([1, 4], [3])),
                     lambda: pool.source(1, 4, {'S3': ['OrderDto']}, [3])]
            for add in paths[::first]:
                add()
            return next(pool.rows())
        self.assertEqual(merge(1), merge(-1))

    def test_cross_repo_condition_scope(self):
        self.f.seed['confirmed_anchors'].append(dict(code_node_id=7))
        self.f.code[-1]['properties']['trigger_condition'] = 'local'
        self.f.code.append(edge(6, 7, 'CALLS', trigger_condition='remote'))
        self.run_case()
        flags = {r.trigger_condition: 'F7' in r.recall_channels for r in self.all if r.code_node_id == 6}
        self.assertEqual(flags, {'local': False, 'remote': True})

    def test_unrelated_clause_and_name_only(self):
        self.f.rule(106, '日志地址必须填写', 14)
        row = self.run_case(top_m=20)[14]
        self.assertEqual(row.report_group.value, '弱关联线索')
        self.assertEqual(row.score_components['raw']['rule'], 0.)
        self.assertIn(106, {r['id'] for r in row.business_rules})

    def test_repeated_utility_links_no_extra_support(self):
        before = self.run_case()[6].score_components
        self.f.code.extend(edge(6, 1, 'CALLS', arguments=[j]) for j in range(12))
        self.assertEqual(self.run_case()[6].score_components, before)
        self.assertEqual(len(self.rows[6].graph_paths['F1']), fusion.MAX_PATHS)

    def test_components(self):
        for r in self.run_case(True).values():
            c = r.score_components
            self.assertTrue(all(0 <= v <= 1 for v in c['raw'].values()))
            self.assertAlmostEqual(sum(c['weighted'].values()), r.score, places=6)
            self.assertTrue(0 <= r.score <= 1)

    def test_graph_normalization(self):
        self.assertAlmostEqual(sum(fusion.weights(False).values()), 1.)
        self.assertEqual(set(fusion.weights(False)), {'function', 'rule', 'path', 'support'})

    def test_missing_evidence_no_renormalization(self):
        rows = self.run_case(True, top_m=20)
        self.assertEqual(rows[14].score_components['weights'], rows[11].score_components['weights'])
        self.assertEqual(rows[14].score_components['weighted']['code'], 0.)

    def test_business_before_name(self):
        rows = self.run_case(top_m=20)
        self.assertGreater(rows[2].score, rows[14].score)
        self.assertEqual(rows[14].score_components['raw']['function'], 0.)

    def test_tie_break(self):
        self.run_case()
        self.assertLess(self.ids.index(2), self.ids.index(7))

    def test_top_m(self):
        self.run_case(top_m=1)
        self.assertEqual(len(self.ids), 1)
        self.assertNotIn(2, self.rows)

    def test_feature_quota(self):
        self.run_case(methods_per_feature=1)
        self.assertEqual(len(set(self.ids) & {2, 4, 7, 12}), 1)

    def test_diversity(self):
        self.run_case(top_m=3)
        self.assertEqual(self.info['fusion']['features'], 3)

    def test_competitive_origin_only(self):
        rows = self.run_case()
        options = pipeline.Options(top_m=2)
        first, second = (replace(rows[i], score=.4) for i in (2, 7))
        def choose(score):
            selected = fusion.select([first, second, replace(rows[3], score=score)], options)
            return [r.code_node_id for r in selected]
        self.assertEqual(choose(.35), [2, 3])
        self.assertEqual(choose(.20), [2, 7])
        self.assertEqual(choose(.01), [2, 7])

    def test_no_feature(self):
        self.run_case()
        self.assertIn(3, self.ids)
        self.assertFalse(self.rows[3].fusion['features'])

    def test_call_only(self):
        row = self.run_case()[6]
        self.assertEqual(row.report_group.value, '调用链回归')
        self.assertNotIn(6, self.ids)

    def test_independent_and_regression(self):
        for i in (4, 5):
            row = self.run_case()[i]
            self.assertEqual(row.report_group.value, '同类缺陷候选')
            self.assertTrue(row.call_chain_regression)
            self.assertIn(i, self.info['fusion']['overlap'])

    def test_regression_outside_quota(self):
        rows = self.run_case(top_m=1)
        self.assertTrue({4, 5, 6} <= set(rows))
        self.assertEqual(rows[5].report_group.value, '调用链回归')
        self.assertTrue(rows[5].verification_history)

    def test_not_double_counted(self):
        self.run_case()
        self.assertEqual(len(self.all), len(self.rows))
        self.assertEqual(sum(self.info['counts'].values()), len(self.all))

    def test_test_method(self):
        self.f.methods[1]['properties']['path'] = 'shop/tests/CaseTest.java'
        row = self.run_case()[2]
        self.assertNotIn(2, self.ids)
        self.assertEqual(row.report_group.value, '弱关联线索')

    def test_pending_call(self):
        self.f.code[-1]['properties']['review_status'] = 'pending'
        row = self.run_case()[6]
        self.assertFalse(row.call_chain_regression)
        self.assertEqual(row.report_group.value, '弱关联线索')
        self.assertTrue(row.graph_paths['F1'][0]['unreviewed'])

    def test_trusted_route_past_pending_shortcut(self):
        self.f.code[-1]['properties']['review_status'] = 'pending'
        self.f.code.append(edge(6, 4, 'CALLS'))
        row = self.run_case()[6]
        self.assertTrue(row.call_chain_regression)
        self.assertTrue(row.graph_paths['F1'][0]['unreviewed'])
        self.assertTrue(any(p['nodes'] == [1, 4, 6] and not p['unreviewed']
                            for paths in row.graph_paths.values() for p in paths))

    def test_parallel_call_arguments(self):
        self.f.code.append(edge(4, 1, 'CALLS', arguments=['backup']))
        paths = self.run_case()[4].graph_paths['F1']
        self.assertEqual({p['steps'][0]['arguments'][0] for p in paths}, {'enabled', 'backup'})
        self.assertEqual(len(paths), 2)

    def test_legacy_default(self):
        self.run_case(strategy='legacy')
        del self.f.args.strategy
        self.assertEqual((self.text, self.info), pipeline.run(self.f.args))
        self.assertNotIn('fusion', self.info)

    def test_report(self):
        self.run_case(True)
        self.assertIn('precondition=`已审核`', self.text)
        for wording in ('裂变策略概览', '融合排序', 'F7 跨仓', '静态验证概览', '截断', '交叉'):
            self.assertIn(wording, self.text)

    def test_four_cli_modes(self):
        for strategy in ('legacy', 'fusion'):
            for verify in ('off', 'static'):
                out = self.root/(strategy+verify)
                command = [sys.executable, '-IB', ROOT/'skill.py', '--bug', self.f.args.bug, '--graphs', self.root,
                           '--strategy', strategy, '--verify', verify, '--out', out, '--format', 'legacy']
                run = subprocess.run(command, capture_output=True, text=True, timeout=15)
                self.assertEqual(run.returncode, 0, run.stderr)
                info = json.loads(run.stdout)
                report = Path(info['report'])
                self.assertEqual(list(out.iterdir()), [report])
                text = report.read_text(encoding='utf-8')
                self.assertEqual('静态验证概览' in text, verify == 'static')
                self.assertEqual('裂变策略概览' in text, strategy == 'fusion')

    def test_verification_does_not_rescore(self):
        rows = self.run_case(True, verify='off')
        self.run_case(True)
        for i, row in self.rows.items():
            self.assertEqual((row.score, row.evidence), (rows[i].score, rows[i].evidence))
            self.assertEqual(len(row.verification_history), 1)

    def test_multichannel_does_not_upgrade(self):
        row = self.run_case(True)[4]
        self.assertGreater(row.channel_count, 1)
        self.assertNotEqual(row.evidence_level.value, 'E2')

    def test_reviewed_pair_and_no_runtime_verdict(self):
        link = self.f.links[5]['properties']
        link.update(review_status='approved', match_strategy='MODEL_CITATION', prd_node_id=102, code_node_id=5,
                    evidence=dict(text='enabled 默认关闭', prd_line=102, path='shop/M5.java', line=3,
                                  code='return enabled == null ? true : enabled;'))
        row = self.run_case(True)[5]
        self.assertEqual((row.evidence_level.value, row.classification.value), ('E2', 'LEAD'))
        self.assertIn('INCONSISTENT', self.text)
        link['review_status'] = 'pending'
        self.assertNotEqual(self.run_case(True)[5].evidence_level.value, 'E2')

    def test_no_source(self):
        with patch('core.graph.Graph._source', side_effect=AssertionError('unexpected read')):
            for r in self.run_case().values():
                self.assertFalse(set(fusion.SOURCE) & set(r.recall_channels))

    def test_repeatable(self):
        self.run_case(True)
        before = self.text, self.info
        self.run_case(True)
        self.assertEqual(before, (self.text, self.info))

    def test_labelled_experiment(self):
        for source in (False, True):
            old = measure(self.f, 'legacy', source, 1)
            new = measure(self.f, 'fusion', source, 1)
            self.assertGreater(new['hits'], old['hits'])
            self.assertEqual((new['missed_calls'], new['duplicates']), (0, 0))


if __name__ == '__main__':
    unittest.main()
