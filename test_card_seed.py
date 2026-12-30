"""Offline contract checks for the shared Issue card read path and the bugsearch entry."""
from contextlib import redirect_stdout, redirect_stderr
from io import StringIO
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from compare_strategies import Fixture
from core import card_client, card_seed, pipeline
import skill


URL = 'https://issues.example.com/issues/demo-a-123/show'


def card(**changes):
    """Build a default Bug card, overriding fields for each test case."""
    return dict(sequence=123, spacePrefixCode='demo-a', type={'name': 'Bug'}, status='open',
                title='submitOrder 保存异常',
                detail='<p>预期结果：关闭</p><p>实际结果：开启</p><p>复现步骤：提交草稿</p>') | changes


class CardSeedTest(unittest.TestCase):
    """Verify card input parsing, redaction, and local navigation behavior."""

    def setUp(self):
        """Create an isolated temporary directory for this test."""
        tmp = TemporaryDirectory(prefix='单卡测试 ')
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_shared_reader_only_queries_requested_card(self):
        """Read exactly the selected card with the expected safe CLI arguments."""
        payload = {'code': 200, 'cards': [card()]}
        result = SimpleNamespace(returncode=0, stdout=json.dumps(payload))
        with patch.object(card_client.shutil, 'which', return_value='/approved/issue-cli'), \
                patch.object(card_client.subprocess, 'run', return_value=result) as run:
            seed, status = card_seed.load_seed(URL + '?from=hidden#section')
        self.assertEqual(run.call_args.args[0],
                         ['/approved/issue-cli', 'card', 'get', '--sequence', '123', '--space', 'demo-a', '--brief'])
        self.assertFalse(run.call_args.kwargs['shell'])
        self.assertEqual(run.call_args.kwargs['stdin'], subprocess.DEVNULL)
        self.assertEqual((seed['bug_id'], seed['expected_behavior'], seed['actual_behavior'],
                          seed['repro_steps'], status), ('demo-a-123', '关闭', '开启', ['提交草稿'], {}))

    def test_invalid_link_and_wrong_or_non_bug_card(self):
        """Reject malformed URLs and responses that are not the requested Bug."""
        with patch.object(card_client, 'fetch') as fetch:
            for url in (URL.replace('https:', 'http:'), URL.replace('123/show', 'plan/show'),
                        URL.replace('issues.', 'outside.'), URL + '\n', URL.replace('https://', 'https://user@')):
                with self.subTest(url=url), self.assertRaisesRegex(ValueError, '单卡'):
                    card_seed.load_seed(url)
            fetch.assert_not_called()
        for cards in ([], [card(), card()], [card(sequence=124)], [card(spacePrefixCode='other')],
                      [card(type={'name': 'Story'})]):
            with self.subTest(cards=cards), patch.object(card_client, 'fetch', return_value={'cards': cards}):
                with self.assertRaises(ValueError):
                    card_seed.load_seed(URL)

    def test_missing_fields_and_typed_supplement(self):
        """Preserve typed facts and reject conflicting supplement values."""
        with patch.object(card_client, 'fetch', return_value={
                'cards': [card(detail='', expected_behavior=None, actual_behavior=0)]}):
            seed, _ = card_seed.load_seed(URL)
            self.assertEqual(card_seed.missing_behavior(seed), ['expected_behavior'])
            supplement = self.root / 'missing.json'
            supplement.write_text(json.dumps(dict(expected_behavior=False, input_data=None,
                                                  confirmed_anchors=[dict(code_node_id=1)])), encoding='utf-8')
            seed, _ = card_seed.load_seed(URL, supplement)
            self.assertIs(seed['expected_behavior'], False)
            self.assertIs(type(seed['actual_behavior']), int)
            self.assertIsNone(seed['input_data'])
            self.assertEqual(seed['confirmed_anchors'], [dict(code_node_id=1)])
            supplement.write_text('{"actual_behavior": false}', encoding='utf-8')
            with self.assertRaisesRegex(ValueError, '不一致'):
                card_seed.load_seed(URL, supplement)

    def test_ambiguous_fields_and_sensitive_content(self):
        """Ignore ambiguous labels and remove scripts and credential values."""
        with patch.object(card_client, 'fetch', return_value={'cards': [card(
                detail='<p>实际原因待查</p><p>预期结果：</p><p>执行备注：另外提需求</p>')]}):
            seed, _ = card_seed.load_seed(URL)
            self.assertEqual(card_seed.missing_behavior(seed), ['expected_behavior', 'actual_behavior'])
        with patch.object(card_client, 'fetch', return_value={'cards': [card(
                properties=[{'propertyName': '实际结果', 'displayValue': '关闭'}])]}):
            with self.assertRaisesRegex(ValueError, 'actual_behavior 不一致'):
                card_seed.load_seed(URL)
        with patch.object(card_client, 'fetch', return_value={'cards': [card(
                detail=card()['detail'] + '<script>隐藏脚本内容</script><p>token: demo-secret</p>')]}):
            seed, _ = card_seed.load_seed(URL)
            self.assertNotIn('隐藏脚本内容', seed['description'])
            self.assertNotIn('demo-secret', seed['description'])

    def test_nested_card_fields_redact_credential_keys_and_values(self):
        """Redact nested credentials in card fields and supplement JSON."""
        private = {'accessToken': 'nested-secret', 'headers': {'Authorization': 'Bearer abc123'},
                   'items': [{'api_key': 'key-secret', 'safe': 'token: body-secret'}],
                   'tokenizer': 'not-a-credential-key', 'count': 0, 'enabled': False}
        with patch.object(card_client, 'fetch', return_value={'cards': [card(
                detail='', expected_behavior=private, actual_behavior={'safe': 'visible'})]}):
            seed, _ = card_seed.load_seed(URL)
        encoded = json.dumps(seed, ensure_ascii=False)
        for secret in ('nested-secret', 'abc123', 'key-secret', 'body-secret'):
            self.assertNotIn(secret, encoded)
        self.assertIn('visible', encoded)
        self.assertIn('not-a-credential-key', encoded)
        self.assertIs(seed['expected_behavior']['count'], 0)
        self.assertIs(seed['expected_behavior']['enabled'], False)
        supplement = self.root / 'sensitive-supplement.json'
        supplement.write_text(json.dumps({
            'expected_behavior': {'accessToken': 'supplement-secret', 'safe': 'token: supplement-body'}
        }), encoding='utf-8')
        with patch.object(card_client, 'fetch', return_value={'cards': [card(detail='')]}):
            supplemented, _ = card_seed.load_seed(URL, supplement)
        encoded_supplement = json.dumps(supplemented, ensure_ascii=False)
        self.assertNotIn('supplement-secret', encoded_supplement)
        self.assertNotIn('supplement-body', encoded_supplement)
        self.assertNotIn('expected_behavior', supplemented)

    def fixture(self):
        """Write a small graph fixture used by command-level tests."""
        f = Fixture(self.root)
        f.method(1, 'submitOrder')
        f.method(2, 'edit')
        f.rule(101, '保存草稿', 1, 2)
        f.prepare()
        return f

    def cli(self, *args):
        """Run the CLI entry point with isolated arguments and captured output."""
        stdout = StringIO()
        with patch.object(sys, 'argv', ['skill.py', '--format', 'legacy', *map(str, args)]), redirect_stdout(stdout):
            skill.main()
        return json.loads(stdout.getvalue())

    def test_card_and_json_share_analysis_and_report(self):
        """Keep card-backed and JSON-backed analysis behavior equivalent."""
        f = self.fixture()
        f.args.bug.write_text(json.dumps(dict(
            bug_id='demo-a-123', title='submitOrder 保存异常', expected_behavior='关闭', actual_behavior='开启',
            description='预期结果：关闭\n实际结果：开启\n复现步骤：提交草稿', repro_steps=['提交草稿'],
            confirmed_anchors=[dict(code_node_id=1)])), encoding='utf-8')
        extra = self.root / 'supplement.json'
        extra.write_text('{"confirmed_anchors":[{"code_node_id":1}]}', encoding='utf-8')
        with patch.object(card_client, 'fetch', return_value={'cards': [card()]}) as fetch, \
                patch.object(pipeline, 'read_graphs', wraps=pipeline.read_graphs) as read:
            args = ('--graphs', self.root, '--strategy', 'fusion')
            item = self.cli('--issue-card', URL, '--seed-supplement', extra, '--out', self.root / 'card', *args)
            local = self.cli('--bug', f.args.bug, '--out', self.root / 'json', *args)
        fetch.assert_called_once_with('demo-a', 'get', '--sequence', '123')
        self.assertEqual(read.call_count, 2)
        self.assertEqual(item['localization'], 'specified')
        self.assertTrue(item['shortlist'])
        self.assertEqual(item['input_kind'], 'issue')
        self.assertEqual(item['bug_id'], 'demo-a-123')
        self.assertEqual(Path(item.pop('report')).read_text(encoding='utf-8'),
                         Path(local.pop('report')).read_text(encoding='utf-8'))
        self.assertEqual({k: v for k, v in item.items() if k not in ('input_kind', 'bug_id')}, local)

    def test_stopped_card_does_not_load_graph_or_create_report(self):
        """Stop on a non-reproducible status before reading graphs or writing output."""
        self.fixture()
        out = self.root / 'untouched'
        with patch.object(card_client, 'fetch', return_value={'cards': [card(status='暂未复现')]}), \
                patch.object(pipeline, 'read_graphs') as read:
            item = self.cli('--issue-card', URL, '--out', out, '--graphs', self.root)
        read.assert_not_called()
        self.assertEqual((item['localization'], item['report']), ('review_status', None))
        self.assertFalse(out.exists())

    def test_bad_local_inputs_do_not_read_remote_card(self):
        """Validate local arguments before making any card request."""
        self.fixture()
        cases = (
            ('--issue-card', URL, '--graphs', self.root / 'absent'),
            ('--issue-card', URL, '--graphs', self.root, '--bug', self.root / 'bug.json'),
            ('--bug', self.root / 'bug.json', '--graphs', self.root, '--seed-supplement', self.root / 'extra.json'),
        )
        with patch.object(card_client, 'fetch') as fetch:
            for args in cases:
                with self.subTest(args=args), redirect_stderr(StringIO()):
                    with self.assertRaises(SystemExit) as exit_:
                        self.cli(*args)
                    self.assertEqual(exit_.exception.code, 2)
            fetch.assert_not_called()

    def test_incomplete_card_navigates_without_treating_description_as_a_result(self):
        """Use incomplete card text for navigation without claiming a confirmed bug."""
        self.fixture()
        raw = '<div>&lt;p&gt;1、缺少「空」选项&lt;/p&gt;&lt;p&gt;2、筛选结果异常&lt;/p&gt;</div>'
        with patch.object(card_client, 'fetch', return_value={'cards': [card(detail=raw)]}), \
                patch.object(card_client, 'development') as dev, patch.object(pipeline.fusion, 'rank') as rank:
            result = self.cli('--issue-card', URL, '--out', self.root / 'sparse', '--graphs', self.root)
        dev.assert_not_called()  # No source root was authorized.
        rank.assert_not_called()
        self.assertEqual((result['mode'], result['confirmed_bugs'], result['anchors']), ('card_navigation', 0, []))
        self.assertEqual(result['locations'][0]['node_id'], 1)
        report = Path(result['report']).read_text(encoding='utf-8')
        for sentence in ('1、缺少「空」选项', '2、筛选结果异常', '预期结果：未知', '实际结果：未知'):
            self.assertIn(sentence, report)
        self.assertNotIn('<p>', report)

    def test_sparse_only_reads_single_card_association_and_never_runs_dynamic(self):
        """Keep sparse-card lookup scoped and block dynamic verification."""
        self.fixture()
        source = card(detail='只报告结果异常')
        with patch.object(card_client, 'fetch', return_value={'cards': [source]}), \
                patch.object(card_client, 'development', side_effect=ValueError('卡片代码关联不可用')) as dev, \
                patch.object(pipeline.recheck, 'requested', wraps=pipeline.recheck.requested) as recheck:
            result = self.cli('--issue-card', URL, '--graphs', self.root, '--source-root', self.root,
                              '--out', self.root / 'with-gap')
            self.assertIn('卡片代码关联不可用', result['gaps'])
            with redirect_stderr(StringIO()), self.assertRaises(SystemExit) as exc:
                self.cli('--issue-card', URL, '--graphs', self.root, '--verify', 'dynamic')
            self.assertEqual(exc.exception.code, 2)
            self.assertEqual(recheck.call_count, 1)
            dev.assert_called_once_with('demo-a', '123')

    def test_development_lookup_is_scoped_and_checks_returned_identity(self):
        """Restrict development lookup to one card and verify its sequence."""
        with patch.object(card_client, '_request', return_value={'status': 0, 'result': [{'sequence': 123}]}) as call:
            self.assertEqual(card_client.development('demo-a', '123'), {'sequence': 123})
        call.assert_called_once_with('devinfo', 'card', '--space', 'demo-a', '--sequences', '123')
        with patch.object(card_client, '_request', return_value={'status': 0, 'result': [{'sequence': 124}]}):
            with self.assertRaisesRegex(ValueError, '不一致'):
                card_client.development('demo-a', '123')

    def test_failed_cli_does_not_leak_raw_output(self):
        """Replace timeout and malformed response details with safe messages."""
        with patch.object(card_client.subprocess, 'run', side_effect=subprocess.TimeoutExpired('internal', 45)):
            with self.assertRaisesRegex(ValueError, '超时'):
                card_seed.load_seed(URL)
        response = SimpleNamespace(returncode=0, stdout='private service response')
        with patch.object(card_client.subprocess, 'run', return_value=response):
            with self.assertRaisesRegex(ValueError, '未返回有效 JSON') as exc:
                card_seed.load_seed(URL)
        self.assertNotIn(response.stdout, str(exc.exception))


if __name__ == '__main__':
    unittest.main()
