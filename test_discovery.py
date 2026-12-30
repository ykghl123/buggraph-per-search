"""End-to-end discovery over text fixtures only."""
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from compare_fission import fixture
from compare_strategies import Fixture, edge, node
from core import pipeline, source_analysis
from core.models import Candidate, UNKNOWN


def discover(f, **options):
    args = dict(vars(f.args), bug=None, discover=True, source_root=f.root)
    args.pop('fission_mode', None)
    text, summary, groups = pipeline.run(SimpleNamespace(**(args | options)), return_groups=True)
    rows = [r for items in groups.values() for _, _, r in items]
    return text, summary, rows


def implementation(f, i, fallback, *, label='Requirement', repo='shop'):
    body = f'return enabled == null ? {fallback} : enabled;'
    f.method(i, 'entry' + str(i), body, repo=repo)
    text = 'enabled 默认关闭'
    f.rule(100+i, text, i, label=label, review_status='approved', match_strategy='MODEL_CITATION',
           prd_node_id=100+i, code_node_id=i,
           evidence=dict(text=text, prd_line=100+i, path=f'{repo}/M{i}.java', line=3, code=body))


class DiscoveryTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.f = Fixture(self.root)

    def test_invalid_scope_before_io(self):
        for options in ({}, {'term':' '}, {'repo':'shop', 'max_rules':0}, {'term':'x', 'bug':self.f.args.bug},
                        {'source_path':'../outside'}, {'repo':'shop', 'discover_strategies':'A9'}):
            with self.subTest(options=options), self.assertRaises(ValueError):
                discover(self.f, **options)
        with self.assertRaises(ValueError):
            pipeline.run(SimpleNamespace(**vars(self.f.args), repo='shop'))

    def test_intersection_before_source_and_expansion(self):
        f = self.f
        implementation(f, 1, 'true')
        implementation(f, 2, 'true', repo='other')
        f.docs.append(node(500, 'Feature', name='checkout'))
        f.relations.extend([edge(500, 101, 'HAS_CHILD'), edge(500, 102, 'HAS_CHILD')])
        f.code.append(edge(1, 2, 'CALLS'))
        f.prepare()
        (self.root/'other/M2.java').unlink()
        text, info, rows = discover(f, repo='shop', feature_id=500, rule_id=101, term='CHECKOUT',
                                    source_path='shop/M1.java', fission_mode='exploratory', fission_rounds=2)
        self.assertEqual([r.code_node_id for r in rows], [1])
        self.assertEqual(info['discovery']['method_ids'], [1])
        self.assertNotIn('M2.java', text)
        for filters in (dict(rule_id=102, repo='shop'), dict(source_path='sho'), dict(term='absent')):
            with self.assertRaisesRegex(ValueError, '交集'):
                discover(f, **filters)

    def test_logic_and_flow_controls(self):
        f = self.f
        f.method(1, 'same', 'return enabled == enabled;')
        f.method(2, 'special', 'return n != n;', param='double n')
        f.method(3, 'literals', 'String s = "enabled == enabled"; /* if (true) */ return enabled;')
        f.method(4, 'lost', 'out.status = null; return out.ready;')
        f.method(5, 'valid', 'out.ready = enabled; return out.ready;')
        f.method(6, 'dropAll', 'return items.stream().filter(item -> false).isEmpty();')
        f.method(7, 'contradiction', 'if (enabled && !enabled) return true; return false;')
        f.rule(101, '未关联的需求条款')
        f.prepare()
        _, _, rows = discover(f, repo='shop', discover_strategies='A1,A4')
        self.assertEqual({r.code_node_id for r in rows}, {1, 4, 6, 7})
        self.assertTrue(all(r.discovery['grade'] == 'C' and r.actual_behavior is UNKNOWN for r in rows))

    def test_parallel_requires_target_contract_and_merges(self):
        f = self.f
        implementation(f, 1, 'true')
        implementation(f, 2, 'false', repo='partner')
        implementation(f, 3, 'true')
        f.links[-1]['properties']['review_status'] = 'pending'
        f.prepare()
        text, info, rows = discover(f, term='默认关闭')
        self.assertEqual([r.code_node_id for r in rows], [1, 3])
        row = rows[0]
        self.assertEqual(row.discovery['strategies'], ['A2', 'A3', 'A4'])
        self.assertEqual(row.discovery['peers'], [2])
        self.assertEqual((row.discovery['grade'], row.evidence_level.value), ('A', 'E2'))
        self.assertEqual(rows[1].discovery['grade'], 'D')
        self.assertIs(row.actual_behavior, UNKNOWN)
        self.assertEqual(Candidate.from_json(row.to_json()), row)
        self.assertEqual(info['conclusions']['confirmed_bugs'], 0)
        self.assertIn('已确认独立 Bug 0', text)
        self.assertEqual(text.count('## '), 8)
        self.assertEqual(discover(f, repo='shop', discover_strategies='A3')[2], [])

    def test_acceptance_input_control_and_missing_implementation(self):
        f = self.f
        for i, value in enumerate(('true', 'false', 'true'), 1):
            implementation(f, i, value, label='AcceptanceCase')
            f.docs[-1]['properties'].update(precondition='ready', input={'enabled': None}, expected=False)
            f.links[-1]['properties']['precondition'] = 'ready' if i != 3 else 'other'
        f.method(4, 'check')
        f.rule(104, 'enabled 默认关闭', label='AcceptanceCase')
        f.links.extend(edge(i, 4, 'EXERCISES') for i in (101, 102, 103, 104))
        f.prepare()
        _, info, rows = discover(f, term='默认关闭', discover_strategies='A5')
        self.assertEqual([(r.code_node_id, r.discovery['grade']) for r in rows], [(1, 'A'), (3, 'D')])
        self.assertEqual(rows[0].discovery['cases'][0]['result'], '静态偏差')
        self.assertEqual(info['discovery']['gaps'][0]['doc'], 104)
        self.assertEqual(info['discovery']['grades']['D'], 2)
        _, _, rows = discover(f, term='默认关闭', discover_strategies='A2', verify='dynamic')
        by_method = {r.code_node_id: r for r in rows}
        self.assertEqual(by_method[1].verification_history[-1].observation['request']['preconditions']['precondition'], 'ready')
        self.assertEqual(by_method[3].discovery['grade'], 'D')
        self.assertNotIn('request', by_method[3].verification_history[-1].observation)
        self.assertIn('验收前提', by_method[3].static_record.blocked_reason)

    def test_budget_cache_and_graph_fallback(self):
        f, _ = fixture(self.root, 'chain')
        with patch.object(pipeline, 'read_graphs', wraps=pipeline.read_graphs) as load, \
                patch.object(source_analysis, 'analyze', wraps=source_analysis.analyze) as analyze:
            _, summary, rows = discover(f, repo='shop', max_rules=3, max_methods=2, max_findings=1)
        self.assertEqual((load.call_count, analyze.call_count, len(rows)), (1, 2, 1))
        self.assertEqual(summary['discovery']['clipped'], dict(methods=3, rules=1, findings=1))
        text, summary, rows = discover(f, rule_id=101, source_root=None)
        self.assertIn('未指定源码', text)
        self.assertEqual((rows[0].discovery['grade'], rows[0].evidence_level.value), ('D', 'E1'))
        self.assertEqual((text, summary), discover(f, rule_id=101, source_root=None)[:2])

    def test_discovery_seed_budget_and_cycle(self):
        f, _ = fixture(self.root, 'diamond')
        _, info, rows = discover(f, repo='shop', max_discovery_seeds=1, fission_mode='exploratory', fission_rounds=2)
        self.assertEqual(info['discovery']['seeds'], 1)
        self.assertEqual(info['fission']['formal_rounds'], 0)
        self.assertGreater(info['fission']['duplicate_hits'], 0)
        self.assertEqual(len(rows), len({r.cross_id for r in rows}))
        self.assertTrue(all(len(r.verification_history) == 1 for r in rows))

    def test_cli_one_report(self):
        f, _ = fixture(self.root, 'chain')
        out = self.root/'out'
        cmd = [sys.executable, '-IB', Path(__file__).with_name('skill.py'), '--graphs', self.root,
               '--discover', '--term', 'amber', '--source-root', self.root, '--out', out, '--verify', 'dynamic']
        self.assertEqual(subprocess.run([*cmd, '--bug', f.args.bug], capture_output=True).returncode, 2)
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        summary = json.loads(result.stdout)
        self.assertEqual(summary['dynamic']['statuses'], {'BLOCKED': 1})
        self.assertEqual(list(out.iterdir()), [out/'RD方案.md'])
        self.assertIn('未指定授权测试适配器', (out/'RD方案.md').read_text(encoding='utf-8'))
