"""Offline functional-regression fixtures; source and tests are never executed."""
from contextlib import redirect_stderr, redirect_stdout
from hashlib import sha256
from io import StringIO
import json
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from compare_strategies import Fixture, edge
from core import card_client, pipeline, revision
import skill


class PredictionReplayTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.f = Fixture(self.root)
        self.body = 'return enabled == null ? true : enabled;'
        self.f.method(1, 'submitOrder', self.body)
        self.f.method(2, 'editDraft', self.body)
        self.f.code.append(edge(1, 2, 'CALLS'))
        for i in (1, 2):
            text = 'enabled 默认关闭'
            self.f.rule(100+i, text, i, match_strategy='MODEL_CITATION', review_status='approved',
                        prd_node_id=100+i, code_node_id=i, evidence=dict(
                            text=text, path=f'shop/M{i}.java', line=3, code=self.body, prd_line=100+i))
        self.f.seed.update(title='submitOrder 默认提醒开启', input_data={'enabled': None})
        self.f.prepare()

    def cli(self, *args, success=True):
        out, err = StringIO(), StringIO()
        if '--out' not in args:
            args += ('--workspace', self.root)
        with patch.object(sys, 'argv', ['skill.py', '--graphs', str(self.root), *map(str, args)]), \
                redirect_stdout(out), redirect_stderr(err):
            if success:
                skill.main()
                return json.loads(out.getvalue())
            with self.assertRaises(SystemExit) as exc:
                skill.main()
            self.assertEqual(exc.exception.code, 2)
            self.assertNotIn('Traceback', err.getvalue())
            return err.getvalue()

    def blind_seed(self, **extra):
        del self.f.seed['confirmed_anchors']
        self.f.seed.update(extra)
        self.f.prepare()

    def test_blind_freezes_one_prediction_file_and_only_reads_located_source(self):
        self.blind_seed()
        (self.root/'shop/M2.java').unlink()  # unrelated source must not be opened
        self.f.method(3, 'submitOrderTest')
        (self.root/'shop/M3.java').unlink()  # graph metadata alone is enough for non-locations
        self.f.prepare()
        target = self.root/'out'
        with patch.object(pipeline.fusion, 'rank', side_effect=AssertionError('no fission')), \
                patch.object(revision.subprocess, 'run', side_effect=AssertionError('no subprocess')):
            summary = self.cli('--blind', '--bug', self.f.args.bug, '--source-root', self.root, '--out', target)
        path = Path(summary['prediction'])
        raw = path.read_bytes()
        self.assertEqual([path], list(target.iterdir()))
        self.assertEqual(summary['prediction_sha256'], sha256(raw).hexdigest())
        self.assertIsNone(summary['report'])
        data = json.loads(raw)
        self.assertEqual(data['graph_fingerprints']['merged'], sha256(self.f.args.merged.read_bytes()).hexdigest())
        self.assertEqual(set(data['graph_fingerprints']), {'code', 'prd', 'merged'})
        self.assertEqual(set(data['source_fingerprints']), {'shop/M1.java'})
        self.assertEqual([p['node'] for p in data['predictions']], [1])
        self.assertEqual(data['predictions'][0]['proposed_input'], {'enabled': None})
        self.assertEqual(data['predictions'][0]['control'], {'input': {'enabled': True}, 'expected': True})
        self.assertFalse(data['tests_executed'])
        self.assertEqual(data['confirmed_bugs'], 0)
        self.cli('--blind', '--bug', self.f.args.bug, '--out', target, success=False)
        self.assertEqual(path.read_bytes(), raw)

    def test_blind_excludes_test_paths_and_treats_unknown_facts_as_unknown(self):
        self.blind_seed()
        del self.f.seed['expected_behavior']
        self.f.method(3, 'submitOrder')
        props = self.f.methods[-1]['properties']
        props['path'] = 'shop/tests/M3.java'
        self.f.prepare()
        result = self.cli('--blind', '--bug', self.f.args.bug)
        data = json.loads(Path(result['prediction']).read_bytes())
        self.assertEqual([p['node'] for p in data['predictions']], [1])
        self.assertEqual(data['predictions'][0]['expected'], '未知')
        self.assertEqual(data['source_fingerprints'], {})

    def test_blind_card_title_only_and_rejects_answer_fields_or_execution(self):
        url = 'https://issues.example.com/issues/demo-42/show'
        fake = dict(sequence=42, spacePrefixCode='demo', type={'name': 'Bug'},
                    title='submitOrder 默认提醒开启', status='open',
                    detail='实际结果：editDraft answer', expectedBehavior='never copied')
        with patch.object(card_client, 'fetch', return_value={'cards': [fake]}) as fetch:
            with patch.object(card_client, 'development', side_effect=AssertionError('no commit lookup')):
                result = self.cli('--blind', '--issue-card', url, '--source-root', self.root,
                                  '--out', self.root / 'blind-card')
        fetch.assert_called_once_with('demo', 'get', '--sequence', '42')
        data = json.loads(Path(result['prediction']).read_bytes())
        self.assertEqual(data['seed']['description'], '')
        self.assertNotIn('expected_behavior', data['seed'])
        self.assertEqual(data['predictions'][0]['node'], 1)
        self.assertIn('不能', self.cli('--blind', '--issue-card', url, '--verify', 'dynamic', success=False))
        self.assertIn('答案', self.cli('--blind', '--bug', self.f.args.bug, success=False))

    def git(self, *args):
        return subprocess.check_output(['git', '-C', str(self.root/'shop'), *args], text=True).strip()

    def commit_fixture(self):
        if not shutil.which('git'):
            self.skipTest('Git not available')
        self.git('init', '-q')
        self.git('add', 'M1.java', 'M2.java')
        self.git('-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.test',
                 '-c', 'commit.gpgsign=false', 'commit', '-qm', 'fixture')
        return self.git('rev-parse', 'HEAD')

    def history(self, commit, **options):
        return self.cli('--bug', self.f.args.bug, '--source-root', self.root, '--strategy', 'fusion',
                        '--revision-repo', 'shop', '--revision', commit, **options)

    def test_replay_reads_pinned_commit_without_using_head_or_worktree(self):
        old = self.commit_fixture()
        path = self.root/'shop/M2.java'
        modified = path.read_text().replace('? true :', '? false :')
        path.write_text(modified)
        self.git('add', 'M2.java')
        self.git('-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.test',
                 '-c', 'commit.gpgsign=false', 'commit', '-qm', 'changed')
        head = self.git('rev-parse', 'HEAD')
        path.unlink()
        summary = self.history(old)
        report = Path(summary['report']).read_text(encoding='utf-8')
        self.assertIn(old, report)
        self.assertIn('INCONSISTENT', report)
        self.assertEqual(summary['replay']['commit'], old)
        self.assertFalse(summary['replay']['tests_executed'])
        self.assertEqual(summary['replay']['confirmed_bugs'], 0)
        self.assertEqual(self.git('rev-parse', 'HEAD'), head)
        self.assertFalse(path.exists())
        self.assertIn('未对齐', self.history(head, success=False))

    def test_replay_rejects_unknown_commit_and_missing_blob(self):
        self.commit_fixture()
        self.assertIn('不会回退', self.history('0'*40, success=False))
        self.assertIn('完整', self.history('HEAD', success=False))
        self.f.method(3, 'notInCommit', self.body)
        self.f.prepare()
        self.assertIn('缺少普通源码文件', self.history(self.git('rev-parse', 'HEAD'), success=False))

    def test_replay_keeps_other_repositories_and_tests_out_of_scope(self):
        commit = self.commit_fixture()
        self.f.method(3, 'editDraft', self.body, repo='other')
        self.f.method(4, 'editDraft', self.body)
        self.f.methods[-1]['properties']['path'] = 'shop/tests/M4.java'
        self.f.code.extend((edge(1, 3, 'CALLS'), edge(1, 4, 'CALLS')))
        self.f.prepare()
        report = self.history(commit)
        text = Path(report['report']).read_text(encoding='utf-8')
        self.assertNotIn('other/M3.java', text)
        self.assertNotIn('shop/tests/M4.java', text)
        self.assertEqual(report['fusion']['regression'], 1)
        self.assertEqual([node for node, _ in report['shortlist']], [2])

    def test_sparse_card_uses_pinned_change_only_as_a_location(self):
        self.commit_fixture()
        path = self.root/'shop/M1.java'
        path.write_text(path.read_text(encoding='utf-8') + '\n')
        self.git('add', 'M1.java')
        self.git('-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.test',
                 '-c', 'commit.gpgsign=false', 'commit', '-qm', 'one related change')
        commit = self.git('rev-parse', 'HEAD')
        url = 'https://issues.example.com/issues/demo-42/show'
        fake = dict(sequence=42, spacePrefixCode='demo', type={'name': 'Bug'},
                    title='editDraft 页面筛选异常', status='open')
        activity = dict(codeReview=[dict(projectName='team/shop', commitId=commit)],
                        codeMerge=[dict(projectName='team/shop', gitCommits=[commit])])
        with patch.object(card_client, 'fetch', return_value={'cards': [fake]}), \
                patch.object(card_client, 'development', return_value=activity):
            stale = self.cli('--issue-card', url, '--source-root', self.root, '--out', self.root/'stale')
            self.assertEqual(stale['localization'], 'files_only')
            self.assertEqual(stale['related_commits'][0]['files'], ['shop/M1.java'])
            self.assertEqual(stale['locations'], [])
            self.f.methods[0]['properties']['file_sha256'] = sha256(path.read_bytes()).hexdigest()
            self.f.prepare()
            path.unlink()  # Compatible blob must come from the commit, not current checkout.
            fresh = self.cli('--issue-card', url, '--source-root', self.root, '--out', self.root/'aligned')
        self.assertEqual(len(fresh['related_commits']), 1)
        self.assertEqual(fresh['related_commits'][0]['aligned_files'], ['shop/M1.java'])
        self.assertEqual([row['node_id'] for row in fresh['locations']], [1])
        self.assertEqual((fresh['confirmed_bugs'], fresh['anchors'], fresh['tests_executed']), (0, [], False))


if __name__ == '__main__':
    unittest.main()
