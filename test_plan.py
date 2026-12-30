"""Plan format (A/B/C candidate tables) and the two model-assisted steps, with a fake client."""
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
from compare_strategies import labelled
from core import llm, llm_review, pipeline
from core import plan as plan_format


class FakeClient:
    """Provide deterministic model responses for plan tests."""

    model = 'fake-model'

    def __init__(self, reply):
        """Initialize the reply factory and request history."""
        self.reply, self.calls, self.cached, self.prompts = reply, 0, 0, []

    def ask(self, system, user):
        """Record a prompt and return its configured fake response."""
        self.calls += 1
        self.prompts.append((system, json.loads(user.split('\n')[0])))
        return self.reply(json.loads(user.split('\n')[0])) if callable(self.reply) else self.reply


class PlanTest(unittest.TestCase):
    """Test structured plans, model review and CLI output."""

    def setUp(self):
        """Build a temporary labelled graph fixture for each test."""
        folder = TemporaryDirectory(prefix='plan 三图 ')
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.f = labelled(self.root)
        self.f.prepare()

    def plan(self, source=True, **options):
        """Run the pipeline with fixture paths and selected options."""
        args = SimpleNamespace(**{**vars(self.f.args), 'source_root': self.root if source else None,
                                  'format': 'plan', **options})
        content, summary = pipeline.run(args)
        return content, summary

    def test_plan_tables_and_tiers(self):
        """Check report sections, candidate tiers and stable plan keys."""
        content, summary = self.plan()
        plan = summary['plan']
        self.assertEqual(summary['format'], 'plan')
        self.assertTrue(content.startswith('# BUG裂变方案：'))
        self.assertIn('## 3. 裂变出的候选清单', content)
        for tier in 'ABC':
            self.assertIn(f'### {tier} 级', content)
        self.assertIn('| 优先级 | 文件 | 函数 | 行号 | 裂变依据 | 相关功能 | 大模型判定 |', content)
        by_node = {c['node']: c for c in plan['candidates']}
        # 4 and 6 call the seed directly; the seed itself is never a candidate.
        self.assertEqual((by_node[4]['kind'], by_node[4]['tier']), ('直接调用方', 'A'))
        self.assertEqual(by_node[6]['tier'], 'A')
        self.assertNotIn(1, by_node)
        keys = [c['key'] for c in plan['candidates']]
        self.assertEqual(len(keys), len(set(keys)))
        self.assertTrue(all(c['source'] for c in plan['candidates'] if c['tier'] in 'AB'))
        self.assertIn('未复核', content)
        json.dumps(plan, ensure_ascii=False)  # plan.json must serialize

    def test_legacy_flag_and_unsupported_modes(self):
        """Check the legacy output mode omits plan-only data."""
        content, summary = self.plan(format='legacy')
        self.assertEqual(summary['format'], 'legacy')
        self.assertNotIn('plan', summary)
        self.assertNotIn('裂变出的候选清单', content)

    def test_graph_mode_has_no_source(self):
        """Check graph-only review tasks do not claim source text."""
        _, summary = self.plan(source=False)
        doc = llm_review.build_tasks(summary['plan'])
        self.assertTrue(all(t['source'] is None for t in doc['tasks']))

    def test_annotate_retier_keeps_rule_tier(self):
        """Check model annotations preserve the original rule tier."""
        _, summary = self.plan()
        plan = summary['plan']
        target = next(c for c in plan['candidates'] if c['tier'] == 'A')
        node = target['node']

        def reply(data):
            return dict(items=[dict(key=c['key'], feature='订单折扣校验', impact='折扣上限失效',
                                    tier='C' if c['key'] == target['key'] else c['rule_tier'], reason='仅名称相似')
                               for c in data['candidates']])
        client = FakeClient(reply)
        llm_review.annotate(plan, client)
        moved = next(c for c in plan['candidates'] if c['node'] == node)
        self.assertEqual((moved['tier'], moved['tier_rule']), ('C', 'A'))
        self.assertTrue(moved['key'].startswith('C'))
        self.assertEqual(moved['feature'], '订单折扣校验')
        self.assertEqual(plan['llm']['annotate']['retiered'], 1)
        self.assertIn('调整分级 1 项', plan_format.render(plan))

    def test_verify_validation_and_merge(self):
        """Check evidence validation and the merged review report."""
        _, summary = self.plan()
        plan = summary['plan']
        doc = llm_review.build_tasks(plan, tiers=('A', 'B'))
        self.assertEqual(doc['tasks'][0]['key'], '种子')
        first = doc['tasks'][1]
        line = int(first['source'][0][1:first['source'][0].index(':')])

        def reply(data):
            if data['candidate']['key'] == first['key']:
                return dict(verdict='CONFIRMED', relation='INDEPENDENT', reason='同样缺少上限判断',
                            evidence_lines=[line, 99999], fix='补充上限判断',
                            test=dict(input='discountRate=30', expected='false', control='discountRate=10'))
            return dict(verdict='CONFIRMED', relation='PROPAGATED', reason='无行号', evidence_lines=[])
        verdicts, errors, info = llm_review.verify(doc, FakeClient(reply), workers=2)
        self.assertFalse(errors)
        v = verdicts[first['id']]
        self.assertEqual((v['verdict'], v['evidence_lines']), ('CONFIRMED', [line]))
        self.assertIn('剔除 1 个', v['note'])
        others = [x for k, x in verdicts.items() if k != first['id']]
        self.assertTrue(all(x['verdict'] == 'SUSPECTED' for x in others))  # no evidence line -> downgraded
        seed = verdicts[doc['tasks'][0]['id']]
        self.assertEqual(seed['relation'], 'NONE')
        text = llm_review.merge(plan, verdicts, info)
        self.assertIn('确认存在·独立缺陷', text)
        self.assertIn('补充上限判断', text)
        self.assertIn('discountRate=30', text)
        self.assertIn('大模型确认的独立缺陷', text)

    def test_invalid_verdict_retries_then_fails(self):
        """Check invalid model verdicts are retried and reported."""
        _, summary = self.plan()
        doc = llm_review.build_tasks(summary['plan'], max_tasks=1)
        client = FakeClient(dict(verdict='MAYBE', reason='x'))
        verdicts, errors, info = llm_review.verify(doc, client, workers=1)
        self.assertFalse(verdicts)
        self.assertEqual(len(errors), len(doc['tasks']))
        self.assertEqual(client.calls, 2 * len(doc['tasks']))

    def test_agent_verdicts_validated(self):
        """Check imported agent verdicts are validated against tasks."""
        _, summary = self.plan()
        doc = llm_review.build_tasks(summary['plan'], max_tasks=2)
        ids = [t['id'] for t in doc['tasks']]
        verdicts, errors = llm_review.load_verdicts(doc, dict(verdicts=[
            dict(id=ids[1], verdict='NOT_BUG', relation='INDEPENDENT', reason='已有判断'),
            dict(id='nope', verdict='NOT_BUG', reason='x'),
            dict(id=ids[2], verdict='CONFIRMED')]))
        self.assertEqual(verdicts[ids[1]]['relation'], 'NONE')
        self.assertEqual(set(errors), {'nope', ids[2]})

    def test_secrets_redacted_in_source(self):
        """Check source snippets redact credential-like values."""
        (self.root / 'shop/M4.java').write_text(
            'class M4 {\nboolean checkout(Boolean enabled) {\nString token = "abc123";\nreturn enabled;\n}\n}',
            encoding='utf-8')
        self.f.methods[[m['node_id'] for m in self.f.methods].index(4)]['properties']['end_line'] = 5
        self.f.prepare()
        args = SimpleNamespace(**{**vars(self.f.args), 'source_root': self.root, 'format': 'plan', 'verify': 'off'})
        _, summary = pipeline.run(args)
        c = next(c for c in summary['plan']['candidates'] if c['node'] == 4)
        self.assertNotIn('abc123', json.dumps(c['source']))


class ConfigTest(unittest.TestCase):
    """Test model configuration and client caching behavior."""

    def write(self, text):
        """Write a temporary model configuration for a test."""
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = Path(folder.name) / 'llm.toml'
        path.write_text(text, encoding='utf-8')
        return path

    def test_rejects_plain_key_and_missing_env(self):
        """Reject plaintext keys and missing environment variables."""
        with self.assertRaisesRegex(ValueError, '明文'):
            llm.load_config(self.write('model="m"\nurl="https://x"\napi_key="k"\n'))
        with patch.dict(os.environ, {}, clear=True), self.assertRaisesRegex(ValueError, '未设置'):
            llm.load_config(self.write('model="m"\nurl="https://x"\napi_key_env="BUGSEARCH_TEST_KEY"\n'))
        with self.assertRaisesRegex(ValueError, '环境变量名'):
            llm.load_config(self.write('model="m"\nurl="https://x"\napi_key_env="sk-123 456"\n'))

    def test_endpoint_and_parse(self):
        """Check endpoint normalization and model JSON parsing."""
        with patch.dict(os.environ, {'BUGSEARCH_TEST_KEY': 'k'}):
            cfg = llm.load_config(self.write('model="m"\nurl="https://x/v1/"\napi_key_env="BUGSEARCH_TEST_KEY"\n'))
        self.assertEqual(cfg['endpoint'], 'https://x/v1/chat/completions')
        self.assertNotIn('k', cfg.values())
        self.assertEqual(llm.parse_json('```json\n{"a": 1}\n```'), {'a': 1})
        with self.assertRaises(llm.LLMError):
            llm.parse_json('no json')

    def test_cache_and_token_never_returned(self):
        """Check prompt caching and that model errors never expose tokens."""
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        cfg = dict(model='m', endpoint='https://x/chat/completions', env='BUGSEARCH_TEST_KEY', timeout=5)
        client = llm.Client(cfg, cache=Path(folder.name) / 'c', retries=0)
        with patch.dict(os.environ, {'BUGSEARCH_TEST_KEY': 'secret-token'}), \
                patch.object(client, '_post', return_value='{"ok": true}') as post:
            self.assertEqual(client.ask('s', 'u'), {'ok': True})
            self.assertEqual(client.ask('s', 'u'), {'ok': True})
        self.assertEqual((post.call_count, client.cached), (1, 1))
        leaky = llm.Client(cfg, retries=0)
        with patch.dict(os.environ, {'BUGSEARCH_TEST_KEY': 'secret-token'}), \
                patch.object(leaky, '_post', side_effect=llm.LLMError('模型响应无效')):
            with self.assertRaises(llm.LLMError) as ctx:
                leaky.ask('s', 'u')
        self.assertNotIn('secret-token', str(ctx.exception))


class CliTest(unittest.TestCase):
    """Exercise the verification CLI end to end."""

    def test_cli_writes_plan_and_verify_round_trip(self):
        """Exercise CLI plan generation, task export and verdict merging."""
        folder = TemporaryDirectory(prefix='plan cli ')
        self.addCleanup(folder.cleanup)
        root = Path(folder.name).resolve()
        f = labelled(root)
        f.prepare()
        out = root / 'result'
        run = subprocess.run([sys.executable, '-IB', ROOT / 'skill.py', '--bug', f.args.bug, '--graphs', root,
                              '--source-root', root, '--strategy', 'fusion', '--out', out],
                             capture_output=True, text=True, timeout=15)
        self.assertEqual(run.returncode, 0, run.stderr)
        info = json.loads(run.stdout)
        self.assertNotIn('candidates', json.dumps(info.get('plan', '')))
        self.assertEqual(sorted(p.name for p in out.iterdir()), ['RD方案.md', 'plan.json'])
        tasks = subprocess.run([sys.executable, '-IB', ROOT / 'verify.py', 'tasks', '--run', out],
                               capture_output=True, text=True, timeout=15)
        self.assertEqual(tasks.returncode, 0, tasks.stderr)
        doc = json.loads((out / 'verify_tasks.json').read_text(encoding='utf-8'))
        answer = root / 'agent.json'
        answer.write_text(json.dumps(dict(verdicts=[dict(id=t['id'], verdict='INSUFFICIENT', reason='需运行确认')
                                                    for t in doc['tasks']])), encoding='utf-8')
        merged = subprocess.run([sys.executable, '-IB', ROOT / 'verify.py', 'merge', '--run', out,
                                 '--verdicts', answer], capture_output=True, text=True, timeout=15)
        self.assertEqual(merged.returncode, 0, merged.stderr)
        final = (out / 'RD方案_已验证.md').read_text(encoding='utf-8')
        self.assertIn('证据不足', final)
        self.assertIn('模型 `Agent`', final)
        again = subprocess.run([sys.executable, '-IB', ROOT / 'verify.py', 'merge', '--run', out,
                                '--verdicts', answer], capture_output=True, text=True, timeout=15)
        self.assertEqual(again.returncode, 2)  # never overwrite without --force

    def test_cli_llm_steps_against_local_server(self):
        """Exercise model steps against a local OpenAI-compatible server."""
        from http.server import BaseHTTPRequestHandler, HTTPServer
        from threading import Thread

        seen = []

        class Handler(BaseHTTPRequestHandler):
            """Return deterministic model responses from a local test server."""

            def do_POST(self):
                """Parse a request and return a fake model answer."""
                body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                seen.append(self.headers['Authorization'])
                data = json.loads(body['messages'][1]['content'].split('\n')[0])
                if 'candidates' in data:
                    answer = dict(items=[dict(key=c['key'], feature='折扣', impact='上限失效', tier=c['rule_tier'])
                                         for c in data['candidates']])
                else:
                    answer = dict(verdict='SUSPECTED', relation='PROPAGATED', reason='依赖种子结果')
                payload = json.dumps(dict(choices=[dict(message=dict(content=json.dumps(answer)))])).encode()
                self.send_response(200)
                self.send_header('Content-Length', str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args):
                """Silence HTTP server logging during the test."""
                pass

        server = HTTPServer(('127.0.0.1', 0), Handler)
        Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        folder = TemporaryDirectory(prefix='plan llm ')
        self.addCleanup(folder.cleanup)
        root = Path(folder.name).resolve()
        f = labelled(root)
        f.prepare()
        config = root / 'llm.toml'
        config.write_text(f'model="fake"\nurl="http://127.0.0.1:{server.server_port}/v1"\n'
                          'api_key_env="BUGSEARCH_TEST_KEY"\n', encoding='utf-8')
        out = root / 'result'
        run = subprocess.run([sys.executable, '-IB', ROOT / 'skill.py', '--bug', f.args.bug, '--graphs', root,
                              '--source-root', root, '--strategy', 'fusion', '--out', out, '--plan-llm',
                              '--llm-verify', '--llm-config', config], capture_output=True, text=True, timeout=30,
                             env={**os.environ, 'BUGSEARCH_TEST_KEY': 'test-secret'})
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertNotIn('test-secret', run.stdout + run.stderr)
        self.assertEqual(set(seen), {'Bearer test-secret'})
        names = {p.name for p in out.iterdir()}
        self.assertTrue({'RD方案.md', 'plan.json', 'verify_tasks.json', 'verdicts.json', 'RD方案_已验证.md'} <= names)
        final = (out / 'RD方案_已验证.md').read_text(encoding='utf-8')
        self.assertIn('疑似·随种子修复', final)
        self.assertIn('第一步大模型 `fake`', final)
        for path in out.rglob('*'):
            if path.is_file():
                self.assertNotIn('test-secret', path.read_text(encoding='utf-8'))

    def test_llm_flags_need_config(self):
        """Require model configuration when model verification is enabled."""
        run = subprocess.run([sys.executable, '-IB', ROOT / 'skill.py', '--bug', 'x.json', '--graphs', '.',
                              '--llm-verify'], capture_output=True, text=True, timeout=15,
                             env={k: v for k, v in os.environ.items() if k != 'BUGSEARCH_LLM_CONFIG'})
        self.assertEqual(run.returncode, 2)
        self.assertIn('--llm-config', run.stderr)


if __name__ == '__main__':
    unittest.main()
