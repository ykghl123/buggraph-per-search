"""Graph-gap fallbacks: source implements, text callers, sibling outliers, deep downstream, caller siblings."""
from collections import defaultdict
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
from compare_strategies import edge, node
from core import gap_recall as gap, pipeline
from core.graph import Graph
from core.pipeline import Options


class _Pool:
    def __init__(self):
        self.paths = defaultdict(list)

    def offer(self, channel, path, context=None):
        self.paths[channel].append(path)

    def targets(self, channel):
        return {p['nodes'][-1] for p in self.paths[channel]}


class Repo:
    """Java files plus a code graph: one class node per file, methods located by their declaration lines."""

    def __init__(self, root):
        self.root, self.nodes, self.edges, self.next_id = root, [], [], 1
        self.ids = {}

    def file(self, path, text, *, kind='Class', calls=()):
        lines = text.strip('\n').split('\n')
        (self.root / path).parent.mkdir(parents=True, exist_ok=True)
        (self.root / path).write_text('\n'.join(lines) + '\n', encoding='utf-8')
        owner = None
        depth, current = 0, None
        for n, line in enumerate(lines, 1):
            declared = __import__('re').search(r'\b(?:class|interface)\s+(\w+)', line)
            if declared and owner is None:
                owner = self._node(kind, name=declared[1], path=path)
            method = __import__('re').match(r'\s*(?:public |private |static |protected )*[\w<>]+\s+(\w+)\(([^)]*)\)', line)
            if method and depth == 1:
                name, params = method[1], [p.split()[0] for p in method[2].split(',') if p.strip()]
                end = n
                if '{' in line:
                    level = 0
                    for m, row in enumerate(lines[n - 1:], n):
                        level += row.count('{') - row.count('}')
                        if level == 0:
                            end = m
                            break
                i = self._node('Method', name=name, path=path, start_line=n, end_line=end, param_types=params,
                               source_project=path.split('/')[0])
                self.ids[f'{Path(path).stem}.{name}'] = i
                self.edges.append(edge(owner, i, 'DEFINES_METHOD'))
            depth += line.count('{') - line.count('}')
        return owner

    def _node(self, label, **props):
        i = self.next_id
        self.next_id += 1
        self.nodes.append(node(i, label, **props))
        return i

    def call(self, a, b):
        self.edges.append(edge(self.ids[a], self.ids[b], 'CALLS'))

    def link(self, a, b, kind):
        self.edges.append(edge(self.ids[a], self.ids[b], kind))

    def graph(self, *, source=True):
        raw = dict(nodes=self.nodes, relationships=self.edges)
        return Graph(json.loads(json.dumps(raw)), set(), self.root if source else None, fusion=True)


class GapRecallTest(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory(prefix='gap 召回 ')
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.repo = Repo(self.root)

    def collect(self, g, root, **options):
        pool = _Pool()
        gap.collect(g, [root], Options(**options), pool)
        return pool

    def service(self):
        r = self.repo
        r.file('shop/Refresh.java', '''
package shop;
interface Refresh {
    void refresh(String scope);
}''', kind='Interface')
        r.file('shop/RefreshImpl.java', '''
package shop;
class RefreshImpl implements Refresh {
    public void refresh(String scope) {
        record(scope);
    }
    void record(String scope) {
        save(scope);
    }
    void save(String scope) {
        int x = 1;
    }
}''')
        r.file('shop/Job.java', '''
package shop;
class Job {
    static final String CRON = "0 0 1 * * ?";
    String cron() {
        return CRON;
    }
    void run() {
        service.refresh("pending");
    }
}''')
        r.call('Job.run', 'Refresh.refresh')
        r.call('RefreshImpl.refresh', 'RefreshImpl.record')
        r.call('RefreshImpl.record', 'RefreshImpl.save')

    def test_interface_resolved_from_source_and_seed_class_methods_start_the_walk(self):
        self.service()
        g = self.repo.graph()
        pool = self.collect(g, self.repo.ids['Job.cron'])
        ids = self.repo.ids
        self.assertEqual(pool.targets(gap.DOWNSTREAM), {ids['RefreshImpl.refresh'], ids['RefreshImpl.record'],
                                                        ids['RefreshImpl.save']})
        deepest = next(p for p in pool.paths[gap.DOWNSTREAM] if p['nodes'][-1] == ids['RefreshImpl.save'])
        kinds = [s.get('type') or s['inferred']['kind'] for s in deepest['steps']]
        self.assertEqual(kinds, ['DEFINES_METHOD', 'DEFINES_METHOD', 'CALLS', 'source_implements', 'CALLS', 'CALLS'])

    def test_graph_override_edge_is_used_before_source_inference(self):
        self.service()
        self.repo.link('RefreshImpl.refresh', 'Refresh.refresh', 'OVERRIDES')
        g = self.repo.graph()
        pool = self.collect(g, self.repo.ids['Job.cron'])
        steps = [s for p in pool.paths[gap.DOWNSTREAM] for s in p['steps']]
        self.assertFalse(any('inferred' in s for s in steps))
        self.assertIn(self.repo.ids['RefreshImpl.save'], pool.targets(gap.DOWNSTREAM))

    def test_existing_shallow_downstream_is_not_repeated(self):
        r = self.repo
        r.file('shop/Plain.java', '''
package shop;
class Plain {
    void seed() {
        a();
    }
    void a() {
        b();
    }
    void b() {
        int x = 1;
    }
}''')
        r.call('Plain.seed', 'Plain.a')
        r.call('Plain.a', 'Plain.b')
        pool = self.collect(r.graph(), r.ids['Plain.seed'])
        self.assertEqual(pool.targets(gap.DOWNSTREAM), set())
        pool = self.collect(r.graph(), r.ids['Plain.seed'], call_depth=1)
        self.assertEqual(pool.targets(gap.DOWNSTREAM), {r.ids['Plain.b']})

    def labels(self):
        rows = ['package demo;', 'class Bucket {']
        for word in ('Alpha', 'Beta', 'Gamma', 'Delta'):
            rows.append(f'    static List<String> sample{word}Values = new ArrayList<>();')
        for word in ('Alpha', 'Beta', 'Gamma'):
            rows.append(f'    static Set<Integer> sample{word}ValuesKindSet = new HashSet<>();')
        bodies = dict(Alpha='return sampleAlphaValues;', Beta='return sampleBetaValues;',
                      Gamma='return sampleGammaValues.subList(0, sampleGammaValues.size() - 1);',
                      Delta='return sampleDeltaValues.subList(1, sampleDeltaValues.size());')
        for word, body in bodies.items():
            rows += [f'    static List<String> getSample{word}Values() {{', f'        {body}', '    }']
        for word, field in (('Alpha', 'Alpha'), ('Beta', 'Alpha'), ('Gamma', 'Gamma')):
            rows += [f'    static boolean isSample{word}ValuesKind(Integer kind) {{',
                     f'        return sample{field}ValuesKindSet.contains(kind);', '    }']
        self.repo.file('demo/Bucket.java', '\n'.join(rows + ['}']))

    def test_sibling_shape_outlier_and_name_field_mismatch(self):
        self.labels()
        ids = self.repo.ids
        pool = self.collect(self.repo.graph(), ids['Bucket.getSampleDeltaValues'])
        gamma, beta = ids['Bucket.getSampleGammaValues'], ids['Bucket.isSampleBetaValuesKind']
        self.assertEqual(pool.targets(gap.OUTLIER), {gamma, beta})
        reasons = {p['nodes'][-1]: p['steps'][-1]['outlier'] for p in pool.paths[gap.OUTLIER]}
        self.assertEqual([r['kind'] for r in reasons[gamma]], ['shape_outlier'])
        self.assertEqual(reasons[beta][0]['kind'], 'name_field_mismatch')
        self.assertEqual((reasons[beta][0]['borrowed'], reasons[beta][0]['own']), (['alpha'], ['beta']))

    def test_outlier_needs_a_family_majority(self):
        self.repo.file('demo/Mixed.java', '''
package demo;
class Mixed {
    static List<String> sampleAlphaValues = new ArrayList<>();
    static List<String> sampleBetaValues = new ArrayList<>();
    static List<String> sampleGammaValues = new ArrayList<>();
    static List<String> getAlphaValues() {
        return sampleAlphaValues;
    }
    static List<String> getBetaValues() {
        return sampleBetaValues.subList(0, 1);
    }
    static List<String> getGammaValues() {
        return sampleGammaValues.subList(1, 2);
    }
}''')
        pool = self.collect(self.repo.graph(), self.repo.ids['Mixed.getAlphaValues'])
        self.assertEqual(pool.targets(gap.OUTLIER), set())

    def text_repo(self):
        r = self.repo
        r.file('core/p/Seed.java', '''
package p;
class Seed {
    static String target() {
        return "x";
    }
}''')
        r.file('web/q/Uses.java', '''
package q;
import p.Seed;
class Uses {
    void use() {
        String a = Seed.target();
    }
    void ignored() {
        // Seed.target() is only mentioned in a comment
        int x = 1;
    }
}''')
        r.file('web/q/Stranger.java', '''
package q;
class Stranger {
    void call() {
        Seed.target();
    }
}''')

    def test_text_caller_needs_import_or_same_package(self):
        self.text_repo()
        ids = self.repo.ids
        pool = self.collect(self.repo.graph(), ids['Seed.target'])
        self.assertEqual(pool.targets(gap.TEXT_CALLER), {ids['Uses.use']})
        step = pool.paths[gap.TEXT_CALLER][0]['steps'][0]['inferred']
        self.assertEqual((step['kind'], step['match'], step['line']), ('text_caller', 'static', 5))

    def test_graph_callers_are_not_reported_as_text_callers(self):
        self.text_repo()
        self.repo.call('Uses.use', 'Seed.target')
        pool = self.collect(self.repo.graph(), self.repo.ids['Seed.target'])
        self.assertEqual(pool.targets(gap.TEXT_CALLER), set())

    def validator(self):
        r = self.repo
        r.file('demo/Sample.java', '''
package demo;
class Sample {
    void runSteps(Item item) {
        stepOne(item);
        stepTwo(item);
        stepThree(item);
        record(item);
    }
    void stepOne(Item item) {
        int a = 1;
    }
    void stepTwo(Item item) {
        int b = 1;
    }
    void stepThree(Item item) {
        finishStep(item);
    }
    void finishStep(Item item) {
        int c = 1;
    }
    void record(Item item) {
        int d = 1;
    }
}''')
        for name in ('stepOne', 'stepTwo', 'stepThree', 'record'):
            r.call('Sample.runSteps', f'Sample.{name}')
        r.call('Sample.stepThree', 'Sample.finishStep')

    def test_caller_siblings_and_their_next_layer(self):
        self.validator()
        ids = self.repo.ids
        pool = self.collect(self.repo.graph(), ids['Sample.stepOne'])
        self.assertEqual(pool.targets(gap.SIBLING), {ids['Sample.stepTwo'], ids['Sample.stepThree']})
        self.assertEqual(pool.targets(gap.SIBLING_CHILD), {ids['Sample.finishStep']})

    def test_graph_only_keeps_caller_siblings_and_skips_source_channels(self):
        self.validator()
        self.labels()
        g = self.repo.graph(source=False)
        pool = self.collect(g, self.repo.ids['Sample.stepOne'])
        self.assertTrue(pool.targets(gap.SIBLING))
        self.assertFalse(pool.paths[gap.TEXT_CALLER] or pool.paths[gap.OUTLIER])
        self.assertTrue(any('跳过源码兜底' in n for n in g.notes))

    def test_downstream_budget_is_reported(self):
        self.service()
        g = self.repo.graph()
        with patch.object(gap, 'MAX_DOWNSTREAM', 1):
            pool = self.collect(g, self.repo.ids['Job.cron'])
        self.assertEqual(len(pool.paths[gap.DOWNSTREAM]), 1)
        self.assertEqual(g.clipped['gap_downstream'], 1)

    def run_pipeline(self, seed, strategy):
        r = self.repo
        doc = node(900, 'Requirement', source_text='样例列表完整', path='spec.md', start_line=1, review_status='approved')
        for name, nodes, links in [('code', r.nodes, r.edges), ('prd', [doc], []), ('merged', r.nodes + [doc], r.edges)]:
            (self.root / f'{name}.json').write_text(json.dumps(dict(nodes=nodes, relationships=links)), encoding='utf-8')
        (self.root / 'bug.json').write_text(json.dumps(dict(
            bug_id='G1', title='样例列表缺项', expected_behavior='完整', actual_behavior='缺一项',
            confirmed_anchors=[dict(code_node_id=seed)])), encoding='utf-8')
        args = SimpleNamespace(bug=self.root / 'bug.json', code=self.root / 'code.json', prd=self.root / 'prd.json',
                               merged=self.root / 'merged.json', source_root=self.root, limit=20, feature_limit=10,
                               feature_depth=2, call_depth=3, top_m=10, methods_per_feature=5,
                               strategy=strategy, verify='static', format='plan')
        return pipeline.run(args)

    def test_plan_tiers_new_channels(self):
        self.labels()
        self.validator()
        _, summary = self.run_pipeline(self.repo.ids['Bucket.getSampleDeltaValues'], 'fusion')
        tiers = {c['method']: (c['tier'], c['kind']) for c in summary['plan']['candidates']}
        self.assertEqual(tiers['getSampleGammaValues'], ('A', '同类实现'))
        self.assertEqual(tiers['isSampleBetaValuesKind'], ('A', '同类实现'))

    def test_legacy_strategy_is_untouched(self):
        self.labels()
        _, summary = self.run_pipeline(self.repo.ids['Bucket.getSampleDeltaValues'], 'legacy')
        reasons = {r for c in summary['plan']['candidates'] for r in c['reasons']}
        self.assertFalse(reasons & set(gap.CHANNELS))


if __name__ == '__main__':
    unittest.main()
