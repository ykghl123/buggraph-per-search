from dataclasses import FrozenInstanceError, replace
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().with_name('skill.py')
sys.path.insert(0, str(SCRIPT.parent))
from core import pipeline
from test_static import JavaTest, StaticTest
from test_fusion import FusionTest
from test_dedup import DedupTest, IndependenceTest
from test_fission import FissionTest
from test_discovery import DiscoveryTest
from test_dynamic import DynamicTest
from test_card_seed import CardSeedTest
from test_prediction_replay import PredictionReplayTest
from core.models import (UNKNOWN, Candidate, Classification, Evidence, EvidenceLevel, EvidenceType,
                         ReportGroup, VerificationRecord, VerificationStatus)


def edge(a, b, kind, **properties):
    return dict(from_id=a, to_id=b, type=kind, properties=properties)


def method(i, name):
    return dict(node_id=i, labels=['Function'], properties=dict(
        name=name, path='草稿 edit.py', start_line=i * 10, end_line=i * 10 + 3))


class ModelTest(unittest.TestCase):
    def test_defaults_are_isolated(self):
        first, second = Candidate(code_node_id=0), Candidate(code_node_id=1)
        self.assertIs(first.verification_status, VerificationStatus.UNVERIFIED)
        self.assertIs(first.classification, Classification.LEAD)
        self.assertIs(first.evidence_level, EvidenceLevel.E0)
        self.assertIs(first.independent_fix, UNKNOWN)
        for key in ('recall_channels', 'business_rules', 'business_context', 'matched_terms', 'graph_paths'):
            self.assertIsNot(first[key], second[key])
        self.assertIsInstance(first.evidence, tuple)
        self.assertIsInstance(first.verification_history, tuple)

    def test_condition_identity_and_json_values(self):
        base = Candidate(seed_id='B42', code_node_id=0, expected_behavior=False, actual_behavior=None,
                         score=0, independent_fix=False, error_mechanism='unknown')
        variants = [replace(base, trigger_condition=v) for v in (UNKNOWN, None, False, 0, 'unknown', {'$unknown': True})]
        self.assertEqual(len({row.candidate_id for row in variants}), len(variants))
        self.assertNotEqual(base.candidate_id, replace(base, error_mechanism='default').candidate_id)
        self.assertEqual(replace(base, trigger_condition={'a': 0, 'b': None}).candidate_id,
                         replace(base, trigger_condition={'b': None, 'a': 0}).candidate_id)
        for row in variants:
            copy = Candidate.from_json(row.to_json())
            self.assertEqual(copy, row)
            self.assertIs(copy.expected_behavior, False)
            self.assertIsNone(copy.actual_behavior)
            self.assertIs(type(copy.score), int)
            self.assertIs(copy.independent_fix, False)
            self.assertIs(copy.parent_id, UNKNOWN)
            self.assertNotIn('parent_id', copy.to_dict())

    def test_legacy_aliases_and_missing_components(self):
        legacy = dict(path='draft.py', line=9, code_node_id=1, channels=['A'], channel_count=1, score=0)
        row = Candidate.from_dict(legacy)
        self.assertEqual((row.file_path, row.declaration, row.recall_channels), ('draft.py', 9, ['A']))
        self.assertNotIn('score_components', row)
        self.assertEqual({key: row[key] for key in legacy}, legacy)
        self.assertEqual(Candidate.from_dict(row.to_legacy()), row)

    def test_merge_retains_paths_and_primary_score(self):
        a = Evidence(EvidenceType.GRAPH, source='A', graph_path={'nodes': [1, 3]})
        b = Evidence(EvidenceType.DATA_FLOW, source='B', graph_path={'nodes': [1, 2, 3]})
        main = Candidate(code_node_id=3, graph_paths={'A': [a.graph_path]}, evidence=(a,), score=.25)
        extra = Candidate(code_node_id=3, graph_paths={'A': [a.graph_path, b.graph_path], 'B': [b.graph_path]},
                          evidence=(a, b), score=3.)
        merged = main.merge_recall(extra)
        self.assertEqual(merged.score, .25)
        self.assertEqual(merged.graph_paths['A'], [a.graph_path, b.graph_path])
        self.assertEqual(merged.recall_channels, ['A', 'B'])
        self.assertEqual(merged.channel_count, 2)
        self.assertEqual(merged.evidence, (a, b))
        self.assertEqual(merged.evidence_level, EvidenceLevel.E1)
        self.assertEqual(main.graph_paths['A'], [a.graph_path])
        with self.assertRaises(ValueError):
            main.merge_recall(replace(extra, trigger_condition=False))

    def test_no_score_or_serialized_verdict_can_confirm(self):
        row = Candidate(score=100, evidence=(Evidence(EvidenceType.GRAPH, inferred=True),
                                              Evidence(EvidenceType.PRD, pending_review=True)))
        self.assertEqual(row.evidence_level, EvidenceLevel.E0)
        for change in (dict(classification='BUG'), dict(evidence_level='E3'), dict(verification_status='VERIFIED'),
                       dict(verification_status='RUNTIME_FAILED'), dict(classification='CONTROL')):
            with self.subTest(change=change), self.assertRaises(ValueError):
                Candidate.from_dict(dict(row.to_dict(), **change))
        with self.assertRaises(FrozenInstanceError):
            setattr(row, 'classification', Classification.BUG)

    def test_blocked_rejected_and_unstable(self):
        with self.assertRaises(ValueError):
            VerificationRecord(conclusion=VerificationStatus.BLOCKED)
        row = Candidate().with_verification(VerificationRecord(conclusion=VerificationStatus.BLOCKED,
                                                               blocked_reason='no fixture'))
        row = row.with_verification(VerificationRecord(conclusion=VerificationStatus.UNSTABLE))
        self.assertIs(row.classification, Classification.LEAD)
        row = row.with_verification(VerificationRecord(conclusion=VerificationStatus.REJECTED))
        self.assertIs(row.classification, Classification.CONTROL)
        self.assertEqual(len(row.verification_history), 3)
        self.assertEqual(Candidate.from_json(row.to_json()), row)

    def setUp(self):
        self.source = Evidence(EvidenceType.SOURCE, source='checkout', content='return 0', checked=True,
                               associated_node=3, file_path='draft.py', start_line=12, snapshot='v1')
        self.prd = Evidence(EvidenceType.PRD, source='requirement', content='return false', checked=True,
                            associated_node=11, file_path='doc.md', start_line=5, snapshot='v1')
        self.runtime = Evidence(EvidenceType.RUNTIME, source='log', content='result: 0', checked=True,
                                associated_node=3, simulated=False, snapshot='v1')
        self.counter = Evidence(EvidenceType.COUNTER, source='review', content='no fallback', checked=True,
                                associated_node=3, snapshot='v1')
        self.record = VerificationRecord(round=1, verification_type='runtime', test_input=None, control=False,
                                         expected_result=False, actual_result=0, conclusion=VerificationStatus.VERIFIED,
                                         evidence=(self.runtime,), counter_evidence=(self.counter,))

    def test_evidence_is_bound_to_target(self):
        row = Candidate(code_node_id=4, evidence=(self.source, self.prd))
        self.assertNotEqual(row.evidence_level, EvidenceLevel.E2)
        for status in (VerificationStatus.RUNTIME_FAILED, VerificationStatus.VERIFIED):
            with self.assertRaises(ValueError):
                row.with_verification(replace(self.record, conclusion=status))
        with self.assertRaises(ValueError):
            replace(row, code_node_id=3).with_verification(
                replace(self.record, counter_evidence=(replace(self.counter, associated_node=4),)))

    def test_static_evidence_requires_checked_pair(self):
        row = Candidate(code_node_id=3, evidence=(self.source, self.prd))
        self.assertIs(row.evidence_level, EvidenceLevel.E2)
        for change in (dict(checked=False), dict(pending_review=True), dict(inferred=True), dict(snapshot='v2')):
            self.assertNotEqual(replace(row, evidence=(self.prd, replace(self.source, **change))).evidence_level,
                                EvidenceLevel.E2)
        checked = row.with_verification(VerificationRecord(conclusion=VerificationStatus.STATIC_CHECKED))
        self.assertIs(checked.classification, Classification.LEAD)

    def test_runtime_and_counter_constraints(self):
        row = Candidate(code_node_id=3, evidence=(self.source, self.prd))
        for change in (dict(simulated=True), dict(simulated=UNKNOWN), dict(pending_review=True),
                       dict(inferred=True), dict(checked=False), dict(content='')):
            with self.subTest(change=change), self.assertRaises(ValueError):
                row.with_verification(replace(self.record, evidence=(replace(self.runtime, **change),)))
        for counter in ((), (replace(self.counter, inferred=True),), (replace(self.counter, snapshot='v2'),)):
            with self.assertRaises(ValueError):
                row.with_verification(replace(self.record, counter_evidence=counter))
        with self.assertRaises(ValueError):
            replace(self.record, actual_result=False)
        failed = row.with_verification(replace(self.record, conclusion=VerificationStatus.RUNTIME_FAILED))
        self.assertIs(failed.classification, Classification.LEAD)

    def test_classification_requires_independent_fix(self):
        row = Candidate(code_node_id=3, evidence=(self.source, self.prd), call_chain_regression=True,
                        report_group=ReportGroup.CALL_CHAIN_REGRESSION).with_verification(self.record)
        self.assertIs(row.evidence_level, EvidenceLevel.E3)
        self.assertIs(row.classification, Classification.LEAD)
        reason = 'Seed repair leaves the separate draft assignment unchanged'
        for independent in (UNKNOWN, False, 1, None):
            with self.assertRaises(ValueError):
                replace(row, classification=Classification.BUG, root_cause='R', fix_point='F',
                        independent_fix=independent, independent_fix_reason=reason)
        impact = replace(row, classification=Classification.IMPACT, root_cause='R', independent_fix=False)
        self.assertIs(impact.classification, Classification.IMPACT)
        with self.assertRaises(ValueError):
            replace(row, classification=Classification.BUG, root_cause='R', fix_point='F', independent_fix=True)
        bug = replace(row, classification=Classification.BUG, root_cause='R', fix_point='F',
                      independent_fix=True, independent_fix_reason=reason)
        self.assertTrue(bug.call_chain_regression)
        self.assertEqual(Candidate.from_json(bug.to_json()), bug)
        self.assertIs(Candidate.from_json(bug.to_json()).verification_history[0].expected_result, False)


class SkillTest(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory(prefix='三图 test ')
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.seed = dict(bug_id='B42', title='edit_draft 保存后提醒仍开启',
                         expected_behavior=False, actual_behavior=True,
                         confirmed_anchors=[dict(file_path='草稿 edit.py', method_name='edit_draft')])
        self.methods = [method(1, 'edit_draft'), method(2, 'edit_video'), method(3, 'save')]
        self.calls = [edge(3, 1, 'CALLS')]
        self.rules = [dict(node_id=i, labels=['Requirement'], properties=dict(
            path='需求.md', start_line=i, source_text=f'{name} 保存时应保留关闭提醒设置'))
            for i, name in enumerate(('草稿', '视频'), 1)]
        self.cross = [edge(11, 1, 'IMPLEMENTED_BY'), edge(12, 2, 'IMPLEMENTED_BY'),
                      edge(11, 3, 'IMPLEMENTED_BY')]

    def prepare(self):
        self.files = {
            'bug.json': self.seed,
            'code_graph.json': dict(nodes=self.methods, relationships=self.calls),
            'prd_graph.json': dict(nodes=self.rules, relationships=[edge(1, 2, 'PARALLEL_WITH', review_status='pending')]),
            'merged_graph.json': dict(nodes=self.methods + [dict(n, node_id=n['node_id'] + 10) for n in self.rules],
                                      relationships=self.calls + self.cross + [edge(11, 12, 'PARALLEL_WITH', review_status='pending')],
                                      metadata={'document_id_map': {str(n['node_id']): n['node_id'] + 10
                                                                    for n in self.rules}}),
        }
        for name, value in self.files.items():
            self.write(name, value)

    def write(self, name, value):
        (self.root / name).write_text(json.dumps(value), encoding='utf-8')

    def cli(self, *args, fail=False):
        args = args or ('--graphs', self.root)
        result = subprocess.run([sys.executable, '-IB', SCRIPT, '--bug', self.root / 'bug.json',
                                 '--out', self.root / 'result', '--format', 'legacy', *args], cwd=self.root,
                                text=True, capture_output=True, timeout=10)
        if fail:
            self.assertEqual(result.returncode, 2, result.stdout)
            self.assertNotIn('Traceback', result.stderr)
            return result.stderr
        self.assertEqual(result.returncode, 0, result.stderr)
        info = json.loads(result.stdout)
        report = Path(info['report'])
        self.assertEqual([report], list((self.root / 'result').iterdir()))
        return info, report.read_text(encoding='utf-8')

    def analyze(self, source=False, **limits):
        self.prepare()
        args = SimpleNamespace(bug=self.root / 'bug.json', code=self.root / 'code_graph.json',
                               prd=self.root / 'prd_graph.json', merged=self.root / 'merged_graph.json',
                               source_root=self.root if source else None, limit=10, feature_limit=10,
                               feature_depth=2, call_depth=3, top_m=20, methods_per_feature=5)
        vars(args).update(limits)
        with patch.object(pipeline, 'report', wraps=pipeline.report) as render:
            text, summary = pipeline.run(args)
        groups = render.call_args.args[6]
        rows = {i: row for group in groups.values() for i, _, row in group}
        for row in rows.values():
            self.assertIsInstance(row, Candidate)
            self.assertEqual(row.seed_id, 'B42')
            self.assertIs(row.expected_behavior, UNKNOWN)
            self.assertIs(row.actual_behavior, UNKNOWN)
            self.assertIs(row.verification_status, VerificationStatus.UNVERIFIED)
            self.assertIs(row.classification, Classification.LEAD)
            self.assertEqual(Candidate.from_json(row.to_json()), row)
        return rows, summary, text

    def test_graph_model_and_original_order(self):
        rows, summary, text = self.analyze()
        self.assertEqual(summary['shortlist'], [(3, .36906), (2, .256058)])
        self.assertEqual(summary['recalled'], 2)
        self.assertEqual(summary['counts'], {'同类缺陷候选': 1, '调用链回归': 1, '弱关联线索': 0})
        self.assertIs(rows[2].report_group, ReportGroup.SAME_CLASS)
        self.assertTrue(any(e.pending_review for e in rows[2].evidence))
        self.assertTrue(any(e.evidence_type == EvidenceType.PRD for e in rows[2].evidence))
        self.assertFalse(any(e.evidence_type == EvidenceType.SOURCE for r in rows.values() for e in r.evidence))
        self.assertTrue(rows[3].call_chain_regression)
        self.assertIn('未执行测试；候选未复现', text)

    def test_source_model_uses_only_existing_write_evidence(self):
        self.source_files()
        _, summary, _ = self.analyze(source=True)
        self.assertEqual(summary['shortlist'], [(3, .41906), (2, .256058)])
        self.seed['confirmed_anchors'][0].update(start_line=11, snippet='enabled = True')
        rows, _, text = self.analyze(source=True)
        writes = [e for e in rows[2].evidence if e.evidence_type == EvidenceType.SOURCE]
        self.assertEqual([(e.start_line, e.content) for e in writes], [(21, 'enabled = True')])
        self.assertFalse(writes[0].checked)
        self.assertNotIn('enabled = True', text)

    def test_text_overlap_does_not_rescore(self):
        del self.seed['confirmed_anchors']
        rows, summary, text = self.analyze()
        self.assertEqual(summary['shortlist'], [(3, .414887), (2, .292867)])
        self.assertIn('文本扩展额外检索', text)
        self.assertEqual(rows[3].channel_count, len(set(rows[3].recall_channels)))
        self.assertIn('REVERSE_CALL_SHARED_UTIL', rows[3].recall_channels)

    def test_feature_quota_keeps_unscored_leads(self):
        self.methods.extend([method(4, 'other'), method(5, 'another')])
        self.cross.extend([edge(12, 4, 'IMPLEMENTED_BY'), edge(12, 5, 'IMPLEMENTED_BY')])
        rows, summary, text = self.analyze(methods_per_feature=1)
        self.assertEqual(summary['recalled'], 4)
        self.assertEqual(summary['shortlist'], [(3, .36906), (2, .256058)])
        self.assertEqual(summary['counts']['同类缺陷候选'], 3)
        self.assertIs(rows[4].score, UNKNOWN)
        self.assertEqual(text.count('   - 排序：'), 2)

    def test_unselected_test_caller_has_separate_scope(self):
        self.methods.append(method(4, 'test_save'))
        self.methods[-1]['properties']['path'] = 'tests/test_save.py'
        self.calls.append(edge(4, 1, 'CALLS'))
        rows, summary, _ = self.analyze(top_m=1)
        self.assertEqual(summary['shortlist'], [(3, .36906)])
        self.assertTrue(rows[4].call_chain_regression)
        self.assertIs(rows[4].report_group, ReportGroup.WEAK_LEAD)
        self.assertIs(rows[4].score, UNKNOWN)
        self.assertTrue(any(e.evidence_type == EvidenceType.CALL_CHAIN for e in rows[4].evidence))

    def test_group_dedup_pending_and_no_overwrite(self):
        self.prepare()
        info, text = self.cli()
        self.assertEqual(info['counts'], {'同类缺陷候选': 1, '调用链回归': 1, '弱关联线索': 0})
        self.assertEqual(info['anchors'], [1])
        self.assertEqual(text.count('`save`'), 1)
        self.assertIn('PARALLEL_WITH', text)
        self.assertIn('待审', text)
        self.assertIn('PRD #2（融合 #12）', text)
        self.assertIn('预期：`false`', text)
        self.assertNotIn('示例条款', text)
        self.cli(fail=True)
        self.assertEqual(Path(info['report']).read_text(encoding='utf-8'), text)

    def test_text_only_separate_paths(self):
        del self.seed['confirmed_anchors']
        self.prepare()
        info, text = self.cli('--code', 'code_graph.json', '--merged', 'merged_graph.json', '--prd', 'prd_graph.json')
        self.assertEqual(info['localization'], 'hypothesis')
        self.assertEqual(info['anchors'], [1])
        self.assertIn('未执行测试', text)

    def test_unresolved_does_not_expand(self):
        del self.seed['confirmed_anchors']
        self.seed['title'] = '库存数量不正确'
        self.prepare()
        info, text = self.cli()
        self.assertEqual(info['localization'], 'unresolved')
        self.assertIn('暂缓扩展', text)
        self.assertNotIn('edit_video', text)

    def test_no_candidate(self):
        self.methods = self.methods[:1]
        self.calls = []
        self.cross = []
        self.prepare()
        _, text = self.cli()
        self.assertIn('未召回其他方法', text)

    def test_ambiguous_anchor(self):
        self.methods.append(method(4, 'edit_draft'))
        self.prepare()
        self.assertIn('匹配 2 处', self.cli(fail=True))

    def test_mixed_prd(self):
        self.prepare()
        self.rules[0]['properties']['source_text'] = '不是本次需求'
        self.write('prd_graph.json', self.files['prd_graph.json'])
        self.assertIn('需求图与融合图不匹配', self.cli(fail=True))

    def test_missing_call(self):
        self.prepare()
        self.write('code_graph.json', dict(nodes=self.methods, relationships=[]))
        self.assertIn('三图关系不一致', self.cli(fail=True))

    def test_bad_cross_endpoint(self):
        self.cross.append(edge(1, 2, 'IMPLEMENTED_BY'))
        self.prepare()
        self.assertIn('跨图关系', self.cli(fail=True))

    def test_rejected_and_pending_calls(self):
        self.cross = []
        self.calls = [edge(3, 1, 'CALLS', review_status='pending'), edge(1, 2, 'CALLS', review_status='rejected')]
        self.prepare()
        info, text = self.cli()
        self.assertEqual(info['counts']['调用链回归'], 0)
        self.assertIn('待审调用', text)
        self.assertNotIn('edit_video', text)

    def test_incomplete_graph_set(self):
        self.prepare()
        self.assertIn('完整', self.cli('--code', 'code_graph.json', fail=True))

    def source_files(self):
        lines = [''] * 33
        for i, name in enumerate(('edit_draft', 'edit_video', 'save'), 1):
            start = i * 10 - 1
            lines[start:start + 4] = [f'def {name}():', '    enabled = True',
                                      '    return enabled', '']
        (self.root / '草稿 edit.py').write_text('\n'.join(lines) + '\n', encoding='utf-8')

    def test_source_mode_write_comparison(self):
        self.seed['confirmed_anchors'][0] = dict(file_path='草稿 edit.py', start_line=11,
                                                 snippet='enabled = True')
        self.prepare()
        self.source_files()
        info, text = self.cli('--graphs', self.root, '--source-root', self.root)
        self.assertEqual(info['mode'], 'source')
        self.assertIn('literal_write=0.200', text)
        self.assertIn('已匹配源码行：`[11]`', text)
        self.assertNotIn('enabled = True', text)

    def test_no_source_fallback(self):
        self.seed['confirmed_anchors'][0]['snippet'] = 'enabled = False'
        self.prepare()
        self.source_files()
        self.assertIn('匹配 0 处', self.cli('--graphs', self.root, '--source-root', self.root, fail=True))
        self.assertFalse((self.root / 'result').exists())
        info, text = self.cli()
        self.assertEqual(info['mode'], 'graph')
        self.assertIn('缺少连续行证据', text)
        self.assertNotIn('literal_write', text)

    def test_source_confinement(self):
        self.prepare()
        self.source_files()
        src = self.root / 'source'
        src.mkdir()
        (src / '草稿 edit.py').symlink_to(self.root / '草稿 edit.py')
        self.assertIn('not allowed', self.cli('--graphs', self.root, '--source-root', src, fail=True))

    def test_prd_inference_and_channel_specific_checks(self):
        self.seed.update(expected_behavior={'labels': ['乙组']}, actual_behavior={'missing_labels': ['乙组']})
        for rule, codes in zip(self.rules, ('101:甲组、102:乙组、103:丙组', '201:甲组、202:乙组、203:丙组')):
            rule['properties']['source_text'] = codes
        self.rules.extend(dict(node_id=i, labels=['Feature'], properties=dict(name=f'分组 {i}')) for i in (3, 4))
        self.prepare()
        for name, off in [('prd_graph.json', 0), ('merged_graph.json', 10)]:
            graph = self.files[name]
            graph['relationships'] = [e for e in graph['relationships'] if e['type'] != 'PARALLEL_WITH']
            graph['relationships'] += [edge(i+2+off, i+off, 'HAS_CHILD') for i in (1, 2)]
            self.write(name, graph)
        before = (self.root / 'merged_graph.json').read_bytes()
        info, text = self.cli()
        self.assertEqual(info['added_relations'], 1)
        self.assertEqual(info['feature_ids'], [13])
        self.assertIn('PARALLEL_WITH', text)
        self.assertIn('目标原文的值', text)
        self.assertIn('核对输出编号 `102`', text)
        self.assertIn('202:乙组', text)
        self.assertEqual((self.root / 'merged_graph.json').read_bytes(), before)

    def test_coverage_not_independent_defect(self):
        self.methods[1]['properties']['path'] = 'src/test/java/VideoTest.java'
        self.prepare()
        info, text = self.cli()
        self.assertEqual(info['counts']['同类缺陷候选'], 0)
        self.assertIn('仅作覆盖线索', text)

    def test_shortlist_does_not_truncate_impact(self):
        self.prepare()
        info, text = self.cli('--graphs', self.root, '--top-m', '1', '--limit', '1')
        self.assertEqual(len(info['shortlist']), 1)
        self.assertEqual(info['counts']['调用链回归'], 1)
        self.assertIn('`save`', text)

    def test_off_phase_one_report(self):
        self.prepare()
        info, text = self.cli('--graphs', self.root, '--verify', 'off')
        self.assertEqual(info['shortlist'], [[3, .36906], [2, .256058]])
        self.assertEqual(info['counts'], {'同类缺陷候选': 1, '调用链回归': 1, '弱关联线索': 0})
        self.assertEqual(sha256(text.encode()).hexdigest(),
                         'b205214dc62b00e3d35674b84af9772e6a18780d8eeea7e0198d263f4c5d5649')

    def test_invalid_new_limits(self):
        self.prepare()
        self.assertIn('feature-depth', self.cli('--graphs', self.root, '--feature-depth', '-1', fail=True))


if __name__ == '__main__':
    unittest.main()
