"""Protocol fixtures only; no real runner, business code or E3 observation."""
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from compare_fission import fixture
from core import pipeline, probe, recheck
from core.models import UNKNOWN, Candidate
from test_discovery import discover


class DynamicTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.f, _ = fixture(self.root, 'chain')
        self.row = discover(self.f, rule_id=102)[2][0]
        self.request = probe.request_for(self.row)

    def reply(self, n=1, **options):
        data = dict(request=dict(self.request, round=n), actual=True, control_actual=True, reset=True,
                    simulated=True, environment='fixture', source='unit', status='ok', duration_ms=1,
                    version=self.request['snapshot'])
        return data | options

    def replay(self, *records):
        path = self.root/'observations.json'
        path.write_text(json.dumps(dict(records=records)), encoding='utf-8')
        return discover(self.f, rule_id=102, verify='dynamic', verify_rounds=len(records),
                        test_adapter='offline:' + str(path))[2][0]

    def test_target_input_and_control(self):
        self.assertEqual(self.request['input'], {'amber': None})
        self.assertIs(self.request['expected'], False)
        self.assertEqual(self.request['control'], dict(input={'amber': True}, expected=True))
        for actual in (False, True, 0, None):
            row = self.replay(self.reply(actual=actual, simulated=False))
            record = row.verification_history[-1]
            self.assertIs(record.observation['matches_expected'], actual is False)
            self.assertIs(record.actual_result, actual)
            self.assertFalse(record.evidence[0].confirmed)
            self.assertEqual((row.verification_status.value, row.evidence_level.value), ('BLOCKED', 'E2'))
            self.assertIs(row.actual_behavior, UNKNOWN)
            self.assertEqual(row.classification.value, 'LEAD')

    def test_unstable_no_vote(self):
        for change in (dict(actual=False), dict(environment='other'), dict(initial_state='dirty')):
            row = self.replay(self.reply(), self.reply(2, **change), self.reply(3))
            self.assertEqual(row.verification_status.value, 'UNSTABLE')
            self.assertEqual([r.round for r in row.verification_history[1:]], [1, 2, 3])
            self.assertEqual(Candidate.from_json(row.to_json()), row)
            self.assertIs(row.actual_behavior, UNKNOWN)

    def test_protocol_failures(self):
        for change, reason in [(dict(control_actual=False), '对照失败'), (dict(version='other'), '快照'),
                               (dict(reset=False), '复位'), (dict(status='environment_error'), 'environment_error'),
                               (dict(request=dict(self.request, round=1, expected=True)), '不匹配')]:
            row = self.replay(self.reply(**change))
            self.assertEqual(row.verification_status.value, 'BLOCKED')
            self.assertIn(reason, row.verification_history[-1].blocked_reason)
            self.assertIs(row.actual_behavior, UNKNOWN)

    def test_reviewed_command_protocol_cache_and_timeout(self):
        with patch.dict(probe.LOCAL_ADAPTERS, {'unit': ('/reviewed/fixture',)}), \
                patch.object(probe.subprocess, 'run') as run:
            run.side_effect = [SimpleNamespace(stdout=json.dumps(self.reply(n))) for n in (1, 2)]
            verifier = recheck.Recheck(probe.resolve('unit'), 2, 1, 5)
            result = verifier.check(self.row)
            self.assertEqual(result, verifier.check(self.row))
            self.assertEqual((run.call_count, verifier.stats['reused']), (2, 1))
            self.assertFalse(run.call_args.kwargs['shell'])
            self.assertEqual(json.loads(run.call_args.kwargs['input'])['round'], 2)
            self.assertEqual(result.evidence_level.value, 'E2')
            self.assertIs(result.actual_behavior, UNKNOWN)
            self.assertIn('模拟', result.verification_history[-1].blocked_reason)
            run.side_effect = subprocess.TimeoutExpired('unit', 5)
            row = recheck.Recheck(probe.resolve('unit'), 1, 1, 5).check(self.row)
            self.assertEqual(row.verification_status.value, 'BLOCKED')
            self.assertIn('超时', row.verification_history[-1].blocked_reason)

    def test_no_adapter_and_seeded_fission(self):
        args = SimpleNamespace(**(vars(self.f.args) | dict(verify='dynamic', verify_rounds=3,
                               fission_mode='confirmed', fission_rounds=2)))
        with patch.object(probe.subprocess, 'run') as run:
            text, summary, groups = pipeline.run(args, return_groups=True)
            self.assertFalse(run.called)
        self.assertIn('未指定授权测试适配器', text)
        self.assertEqual((summary['dynamic']['rounds'], summary['dynamic']['attempts']), (3, 0))
        self.assertEqual(len(summary['fission']['rounds']), 1)
        self.assertEqual(summary['conclusions']['confirmed_bugs'], 0)
        row = next(r for items in groups.values() for i, _, r in items if i == 2)
        self.assertEqual([r.verification_type for r in row.verification_history], ['static', 'dynamic'])
        self.assertEqual(row.static_record.static_analysis['findings'][0]['conclusion'], 'INCONSISTENT')

    def test_no_arbitrary_plugin_and_budget(self):
        with patch.object(probe.subprocess, 'run') as run:
            for name in ('/tmp/runner', 'offline:missing.json'):
                adapter = probe.resolve(name)
                self.assertTrue(adapter.reason)
                self.assertFalse(adapter.command)
            self.assertFalse(run.called)
        adapter = probe.Adapter('offline', records={})
        verifier = recheck.Recheck(adapter, 1, 1, 1)
        blocked = verifier.check(self.row)
        self.assertIn('缺少本候选', blocked.verification_history[-1].blocked_reason)
        other = discover(self.f, rule_id=101)[2][0]
        self.assertIn('预算', verifier.check(other).verification_history[-1].blocked_reason)
        self.assertEqual(verifier.stats['attempts'], 1)

    def test_invalid_options_and_incomplete_repair(self):
        for options in (dict(verify='off', verify_rounds=1), dict(verify='dynamic', verify_timeout=0),
                        dict(verify='dynamic', verify_rounds=21), dict(test_adapter='anything')):
            with self.assertRaises(ValueError):
                recheck.requested(SimpleNamespace(**options))
        proof = dict(fix_point='shop/F:3', root_cause='wrong branch', reason='claim only', independent_fix=True)
        self.assertFalse(recheck._attribution(self.request, self.reply(repair=proof)))
