"""Local fixtures only. Java snippets are input data, never compiled or executed."""
from hashlib import sha256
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
from core import pipeline, source_analysis
from core.models import Candidate, UNKNOWN
from core.rule_validation import parse, validate


def java(body):
    lines = ['boolean save(List<X> items, X x, Boolean enabled, State state) {', *body.splitlines(), '}']
    return source_analysis.analyze(dict(name='save', id=2, path='A.java', start_line=10, end_line=9+len(lines),
                                        lines=dict(enumerate(lines, 10))))


class JavaTest(unittest.TestCase):
    def test_branches(self):
        facts = java('if (!enabled) return false; else { switch(state) { case NEW: return true; default: return false; } }')
        self.assertEqual(facts.of('if')[0]['expression'], '!enabled')
        self.assertEqual(facts.of('if')[0]['action'], 'return false')
        self.assertTrue(facts.of('return')[0]['early'])
        self.assertEqual(facts.of('case')[0]['expression'], 'NEW')
        self.assertEqual(facts.of('switch')[0]['line'], 11)
        self.assertTrue(facts.of('else'))

    def test_assignments(self):
        facts = java('out.enabled = input.enabled;\nout.setEnabled(false);\nreturn out;')
        self.assertEqual([(w['target'], w['line']) for w in facts.of('write')], [('out.enabled', 11), ('out.enabled', 12)])
        self.assertEqual(facts.of('write')[0]['fields'], ['input.enabled'])

    def test_before_and_after(self):
        rule = parse('最多允许 100 条记录')
        for body in ('if (items.size() >= 100) return false; items.add(x); return true;',
                     'items.add(x); if (items.size() > 100) { return false; } return true;'):
            self.assertEqual(validate(rule, java(body))['conclusion'], 'CONSISTENT')
        wrong = java('if (items.size() > 100) return false; items.add(x); return true;')
        self.assertEqual(validate(rule, wrong)['conclusion'], 'INCONSISTENT')
        self.assertEqual(validate(rule, java('if (items.size() > 100) return false; return true;'))['conclusion'],
                         'INSUFFICIENT_EVIDENCE')

    def test_minimum_and_negative(self):
        facts = java('if (items.size() <= 0) return false; return true;')
        self.assertEqual(validate(parse('items 至少 1 条'), facts)['conclusion'], 'CONSISTENT')
        self.assertEqual(java('if (n < -1) return false;').of('comparison')[0]['value'], '-1')

    def test_default(self):
        facts = java('return enabled == null ? true : enabled;')
        self.assertEqual(facts.of('ternary')[0]['branches'], ['true', 'enabled'])
        self.assertEqual(validate(parse('enabled 默认关闭'), facts)['conclusion'], 'INCONSISTENT')
        self.assertEqual(validate(parse('enabled 默认开启'), facts)['conclusion'], 'CONSISTENT')

    def test_required(self):
        rule = parse('enabled 必填')
        self.assertEqual(validate(rule, java('if (enabled == null) return false; return true;'))['conclusion'], 'CONSISTENT')
        self.assertEqual(validate(rule, java('if (enabled != null) return false; return true;'))['conclusion'], 'INCONSISTENT')

    def test_state(self):
        rule = parse('仅当 state 为 OPEN 时允许提交')
        self.assertEqual(validate(rule, java('return state == State.OPEN;'))['conclusion'], 'CONSISTENT')
        self.assertEqual(validate(rule, java('return state == State.CLOSED;'))['conclusion'], 'INCONSISTENT')

    def test_collection(self):
        facts = java('if (items.isEmpty()) return false;\nreturn items.stream().filter(x -> x.ok).flatMap(X::rows).distinct().toList();')
        self.assertEqual([f['target'].split('.')[-1] for f in facts.of('collection')],
                         ['isEmpty', 'stream', 'filter', 'flatMap', 'distinct', 'toList'])

    def test_parallel(self):
        diff = source_analysis.compare(java('if (!enabled) return false; return true;'), java('return enabled;'))
        self.assertEqual([d['kind'] for d in diff], ['if', 'return'])

    def test_mask(self):
        facts = java('/* if (state == null)\nreturn false; */ String s = "if (enabled) return true;";\n// items.add(x);\nreturn enabled;')
        self.assertFalse(facts.of('if') or facts.of('collection'))
        self.assertEqual([f['line'] for f in facts.of('return')], [14])

    def test_conditional_repair_is_unknown(self):
        facts = java('boolean out = false; if (flag) out = enabled; return out;')
        self.assertEqual(validate(parse('返回值应与输入 enabled 一致'), facts)['conclusion'], 'INSUFFICIENT_EVIDENCE')


class StaticTest(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory(prefix='static 三图 ')
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.args = SimpleNamespace(bug=self.root/'bug.json', code=self.root/'code_graph.json',
                                    prd=self.root/'prd_graph.json', merged=self.root/'merged_graph.json',
                                    source_root=self.root, verify='static', limit=10, feature_limit=10,
                                    feature_depth=2, call_depth=3, top_m=20, methods_per_feature=5)
        self.fixture()

    def fixture(self, body='return enabled == null ? true : enabled;', text='enabled 默认关闭',
                caller='return save(enabled);', citation=0):
        lines = ['class A {']
        methods = []
        for i, (name, code) in enumerate([('seed', 'return enabled;'), ('save', body), ('entry', caller)], 1):
            start = len(lines)+1
            lines += [f'boolean {name}(Boolean enabled) {{', *code.splitlines(), '}']
            methods.append(dict(node_id=i, labels=['Method'], properties=dict(name=name, path='repo/A.java',
                                source_project='repo', start_line=start, end_line=len(lines), snapshot='v1',
                                review_status='approved')))
        lines.append('}')
        src = self.root/'repo/A.java'
        src.parent.mkdir(exist_ok=True)
        src.write_text('\n'.join(lines), encoding='utf-8')
        self.file = dict(path='repo/A.java', sha256=sha256(src.read_bytes()).hexdigest(), source_project='repo',
                         review_status='approved')
        self.methods = methods + [dict(node_id=4, labels=['File'], properties=self.file)]
        self.calls = [dict(from_id=a, to_id=b, type='CALLS', properties={}) for a, b in ((1, 2), (3, 2))]
        self.rules = [dict(node_id=11, labels=['Requirement'], properties=dict(path='需求.md', start_line=1,
                           end_line=1, source_text=text, snapshot='v1', review_status='approved'))]
        n = methods[1]['properties']['start_line'] + 1 + citation
        self.link = dict(match_strategy='MODEL_CITATION', review_status='approved', prd_node_id=11, code_node_id=2,
                         evidence=dict(text=text, prd_line=1, path='repo/A.java', line=n, code=lines[n-1]))
        self.cross = [dict(from_id=11, to_id=2, type='IMPLEMENTED_BY', properties=self.link)]
        self.metadata = {}

    def prepare(self):
        seed = dict(bug_id='S1', title='seed 保存偏差', expected_behavior=True, actual_behavior=False,
                    confirmed_anchors=[dict(code_node_id=1)])
        for path, data in [(self.args.bug, seed), (self.args.code, dict(nodes=self.methods, relationships=self.calls)),
                           (self.args.prd, dict(nodes=self.rules, relationships=[], metadata=self.metadata)),
                           (self.args.merged, dict(nodes=self.methods+self.rules, relationships=self.calls+self.cross))]:
            path.write_text(json.dumps(data), encoding='utf-8')

    def run_case(self, **options):
        self.prepare()
        args = SimpleNamespace(**{**vars(self.args), **options})
        with patch.object(pipeline, 'report', wraps=pipeline.report) as render:
            self.text, self.summary = pipeline.run(args)
        self.ranked, groups = render.call_args.args[5:7]
        self.rows = {i: r for group in groups.values() for i, _, r in group}
        for row in self.rows.values():
            self.assertEqual(Candidate.from_json(row.to_json()), row)
            self.assertIn(row.evidence_level.value, ('E0', 'E1', 'E2'))
            self.assertIn(row.classification.value, ('LEAD', 'CONTROL'))
            if args.verify == 'static':
                self.assertEqual(len(row.verification_history), 1)
                record = row.verification_history[0]
                self.assertIs(record.actual_result, UNKNOWN)
                self.assertIs(record.control, UNKNOWN)
                self.assertFalse(any(e.evidence_type.value in ('RUNTIME', 'CONTROL') for e in record.evidence))
        return self.rows[2]

    def blocked(self):
        row = self.run_case()
        self.assertNotEqual(row.evidence_level.value, 'E2')
        self.assertEqual(row.verification_status.value, 'BLOCKED')
        self.assertTrue(row.verification_history[-1].blocked_reason)

    def test_checked_pair(self):
        row = self.run_case()
        self.assertEqual(row.evidence_level.value, 'E2')
        prd, src = row.verification_history[-1].evidence
        self.assertTrue(prd.checked and src.checked)
        self.assertEqual(prd.graph_path, src.graph_path)
        self.assertEqual(prd.snapshot, sha256(self.args.merged.read_bytes()).hexdigest())
        self.assertEqual((prd.associated_node, src.associated_node), (11, 2))

    def test_static_only(self):
        row = self.run_case()
        self.assertEqual((row.verification_status.value, row.classification.value), ('STATIC_CHECKED', 'LEAD'))
        self.assertIn('INCONSISTENT', self.text)
        self.assertIn('明确静态偏差 1', self.text)

    def test_same_file_other_method(self):
        self.link['evidence'].update(line=3, code='return enabled;')
        self.blocked()

    def test_constant_return(self):
        self.fixture('return false;', '返回值应与输入 enabled 一致')
        row = self.run_case()
        self.assertEqual(row.evidence_level.value, 'E2')
        finding = row.verification_history[-1].static_analysis['findings'][0]
        self.assertEqual(finding['conclusion'], 'INCONSISTENT')
        self.assertEqual(finding['control'], 'enabled=false')

    def test_default_after_input_change(self):
        self.fixture('boolean out = (enabled = false);\nout = enabled == null ? true : enabled;\nreturn out;', citation=1)
        row = self.run_case()
        self.assertEqual(row.verification_status.value, 'BLOCKED')
        self.assertIn('INSUFFICIENT_EVIDENCE', self.text)
        self.assertIn('明确静态偏差 0', self.text)

    def test_same_parameter_unrelated_call(self):
        self.fixture('log(enabled);\nreturn enabled == null ? true : enabled;')
        self.blocked()

    def test_no_explicit_snapshot(self):
        del self.methods[1]['properties']['snapshot']
        del self.rules[0]['properties']['snapshot']
        self.blocked()

    def test_missing_review(self):
        del self.link['review_status']
        self.blocked()

    def test_wrong_repository(self):
        self.methods[1]['properties']['source_project'] = 'other'
        self.blocked()

    def add_rule(self, text):
        self.rules.append(dict(node_id=12, labels=['Requirement'],
                               properties=dict(self.rules[0]['properties'], source_text=text)))
        link = dict(self.link, prd_node_id=12, evidence=dict(self.link['evidence'], text=text))
        self.cross.append(dict(self.cross[0], from_id=12, properties=link))

    def test_conflicting_rules(self):
        self.add_rule('enabled 默认开启')
        self.blocked()
        self.assertIn('存在冲突条款', self.text)
        self.assertIn('明确静态偏差 0', self.text)
        self.assertFalse(self.rows[2].verification_history[-1].evidence)

    def test_not_applicable_cannot_hide_another_rule(self):
        self.add_rule('本条款不适用于方法 save。')
        row = self.run_case()
        self.assertEqual(row.classification.value, 'LEAD')
        self.assertIn('明确静态偏差 1', self.text)

    def test_conditional_correction_not_control(self):
        self.fixture('boolean out = false;\nif (flag) out = enabled;\nreturn out;',
                     '返回值应与输入 enabled 一致', citation=1)
        row = self.run_case()
        self.assertEqual(row.classification.value, 'LEAD')
        self.assertIn('下游纠正 POSSIBLE', self.text)

    def test_unversioned_caller(self):
        self.fixture(caller='if (enabled == null) return false;\nreturn save(enabled);')
        del self.methods[2]['properties']['snapshot']
        row = self.run_case()
        checks = row.verification_history[-1].static_analysis['findings'][0]['checks']
        self.assertEqual(next(c['status'] for c in checks if c['direction'] == '前置条件'), 'UNKNOWN')
        self.assertNotIn('前置条件 POSSIBLE', self.text)

    def test_snapshot_conflict(self):
        self.rules[0]['properties']['snapshot'] = 'v2'
        self.blocked()

    def test_metadata_conflict(self):
        self.metadata['snapshot'] = 'other'
        self.blocked()

    def test_missing_hash(self):
        del self.file['sha256']
        self.blocked()

    def test_wrong_hash(self):
        self.file['sha256'] = '0' * 64
        self.blocked()

    def test_missing_source(self):
        with patch('core.graph.Graph._source', side_effect=AssertionError('unexpected read')):
            row = self.run_case(source_root=None)
        self.assertNotEqual(row.evidence_level.value, 'E2')
        self.assertFalse(any(e.evidence_type.value == 'SOURCE' for e in row.evidence+row.verification_history[-1].evidence))
        self.assertIn('未指定源码', self.text)

    def test_pending(self):
        self.link['review_status'] = 'pending'
        self.blocked()

    def test_inferred(self):
        self.link['inferred'] = True
        self.blocked()

    def test_indirect(self):
        self.link['call_path'] = [1, 2]
        self.blocked()

    def test_unrelated(self):
        self.fixture(text='other 默认关闭')
        self.blocked()

    def test_snippet_mismatch(self):
        self.link['evidence']['code'] = 'return enabled;'
        self.blocked()

    def test_wrong_prd(self):
        self.link['evidence']['text'] = 'enabled 默认开启'
        self.blocked()

    def test_unmodeled(self):
        self.fixture(text='按业务习惯决定是否开启')
        self.blocked()
        self.assertIn('INSUFFICIENT_EVIDENCE', self.text)

    def test_overwrite_confirmed(self):
        self.fixture('boolean out = false;\nout = enabled;\nreturn out;', '返回值应与输入 enabled 一致', citation=1)
        row = self.run_case()
        self.assertEqual((row.verification_status.value, row.classification.value), ('REJECTED', 'CONTROL'))
        self.assertIn('下游纠正 CONFIRMED', self.text)
        self.assertIn('已排除 1', self.text)
        self.assertEqual(row.verification_history[-1].counter_evidence[0].graph_path['lines'], [6, 7, 8])

    def test_exception(self):
        self.fixture(text='本条款不适用于方法 save。')
        self.assertEqual(self.run_case().classification.value, 'CONTROL')
        self.assertIn('NOT_APPLICABLE', self.text)

    def test_possible_exception(self):
        self.fixture(text='enabled 默认关闭，特殊情形除外')
        self.assertEqual(self.run_case().classification.value, 'LEAD')
        self.assertIn('合法例外 POSSIBLE', self.text)

    def test_caller_guard(self):
        self.fixture(caller='if (enabled == null) return false;\nreturn save(enabled);')
        row = self.run_case()
        self.assertEqual(row.classification.value, 'LEAD')
        self.assertIn('前置条件 POSSIBLE', self.text)
        self.assertIn('POSSIBLE_INCONSISTENCY', self.text)

    def test_supplement_and_ranking(self):
        self.calls.append(dict(from_id=3, to_id=1, type='CALLS', properties={}))
        self.run_case(verify='off', top_m=1)
        old, summary = self.rows, self.summary
        self.run_case(top_m=1)
        self.assertEqual(self.summary, summary)
        self.assertEqual(len(self.ranked['candidates']), 1)
        self.assertEqual(len(self.rows), 2)
        self.assertTrue(self.ranked['candidates'][0].verification_history)
        self.assertEqual(list(self.rows), list(old))
        for i, row in self.rows.items():
            self.assertEqual(row.candidate_id, old[i].candidate_id)
            self.assertEqual(row.evidence, old[i].evidence)
            self.assertEqual(row.recall_channels, old[i].recall_channels)
            self.assertEqual(row.score, old[i].score)

    def test_cli_default_and_off(self):
        self.prepare()
        results = []
        for mode in ('off', 'static', 'default'):
            cmd = [sys.executable, '-IB', ROOT/'skill.py', '--graphs', self.root, '--bug', self.args.bug,
                   '--source-root', self.root, '--out', self.root/mode, '--format', 'legacy']
            if mode != 'default':
                cmd += ['--verify', mode]
            run = subprocess.run(cmd, text=True, capture_output=True, timeout=10)
            self.assertEqual(run.returncode, 0, run.stderr)
            info = json.loads(run.stdout)
            path = Path(info.pop('report'))
            self.assertEqual(list(path.parent.iterdir()), [path])
            results.append((info, path.read_text(encoding='utf-8')))
        self.assertEqual(results[0][0], results[1][0])
        self.assertEqual(results[1], results[2])
        self.assertIn('静态验证概览', results[1][1])
        self.assertNotIn('静态验证概览', results[0][1])


if __name__ == '__main__':
    unittest.main()
