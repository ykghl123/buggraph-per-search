"""Offline labelled retrieval fixture. The Java text is never compiled or run."""
import argparse
from hashlib import sha256
import json
from pathlib import Path
from statistics import median
import sys
from tempfile import TemporaryDirectory
from time import perf_counter
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
from core import pipeline


def edge(a, b, kind, **props):
    return dict(from_id=a, to_id=b, type=kind, properties=props)


def node(i, label, **props):
    return dict(node_id=i, labels=[label], properties=props)


class Fixture:
    def __init__(self, root):
        self.root = root
        self.methods, self.docs, self.code, self.relations, self.links = [], [], [], [], []
        self.seed = dict(bug_id='R1', title='submitOrder 折扣上限', expected_behavior=False,
                         actual_behavior=True, confirmed_anchors=[dict(code_node_id=1)])
        self.args = SimpleNamespace(bug=root/'bug.json', code=root/'code_graph.json', prd=root/'prd_graph.json',
                                    merged=root/'merged_graph.json', source_root=None, limit=20, feature_limit=10,
                                    feature_depth=2, call_depth=3, top_m=10, methods_per_feature=5,
                                    strategy='fusion', verify='static')

    def method(self, i, name, body='return true;', repo='shop', param='Boolean enabled', **props):
        path = f'{repo}/M{i}.java'
        lines = [f'class M{i} {{', f'boolean {name}({param}) {{', *body.splitlines(), '}', '}']
        data = '\n'.join(lines).encode()
        file = self.root/path
        file.parent.mkdir(exist_ok=True)
        file.write_bytes(data)
        self.methods.append(node(i, 'Method', name=name, path=path, source_project=repo, start_line=2,
                                 end_line=len(lines)-1, snapshot='release', review_status='approved',
                                 file_sha256=sha256(data).hexdigest(), **props))

    def rule(self, i, text, *targets, label='Requirement', **props):
        props.setdefault('review_status', 'approved')
        self.docs.append(node(i, label, source_text=text, path='spec.md', start_line=i, snapshot='release',
                              review_status='approved'))
        for target in targets:
            self.links.append(edge(i, target, 'IMPLEMENTED_BY', **props))

    def prepare(self):
        for path, nodes, links in [(self.args.code, self.methods, self.code),
                                   (self.args.prd, self.docs, self.relations),
                                   (self.args.merged, self.methods+self.docs, self.code+self.relations+self.links)]:
            path.write_text(json.dumps(dict(nodes=nodes, relationships=links)), encoding='utf-8')
        self.args.bug.write_text(json.dumps(self.seed), encoding='utf-8')


# Labels are independent of the strategy output. Related includes regression-only entries.
RELATED = {2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13}
REGRESSION = {4, 5, 6}
FEATURES = {'checkout': {2, 4, 7, 12}, 'validation': {5}, 'acceptance': {8}, 'promotion': {9},
            'approval': {10}, 'import': {11}, 'implementation': {3, 13}}


def labelled(root):
    f = Fixture(root)
    body = 'if (order.discountRate > 20) return false;\nreturn true;'
    f.method(1, 'submitOrder', body, param='OrderDto order')
    for i, name in [(2, 'edit'), (3, 'dispatch'), (4, 'checkout'), (5, 'validate'), (6, 'forward'),
                    (7, 'edit'), (8, 'confirm'), (9, 'discount'), (10, 'authorize'), (12, 'create'), (13, 'delegate')]:
        f.method(i, name, 'return enabled == null ? true : enabled;' if i == 5 else 'return enabled;',
                 repo='partner' if i in (7, 13) else 'shop')
    f.method(11, 'importBatch', 'return payload.discountRate <= 20;', param='OrderDto payload')
    f.method(14, 'submitOrderReport', 'return user.discountRate <= 20;', param='StaffDto user')
    for i in range(15, 25):
        f.method(i, 'submitOrderLog' + str(i), 'return enabled;')
    f.methods.append(node(50, 'Interface', name='OrderHandler'))
    f.code.extend(edge(j, 50, 'IMPLEMENTS') for j in (1, 3, 13))
    f.code.extend([edge(4, 1, 'CALLS', arguments=['enabled']), edge(1, 5, 'CALLS'), edge(6, 1, 'CALLS')])
    f.rule(101, '折扣上限', 1, 2, 4, 7, 12)
    f.rule(102, 'enabled 默认关闭', 5)
    f.rule(103, '确认折扣', 8, label='AcceptanceCase')
    f.rule(104, '促销折扣限制', 9)
    f.rule(105, '审批前提', 10)
    f.relations.extend([edge(101, 103, 'VERIFIES'), edge(101, 104, 'CONSTRAINS'),
                        edge(105, 101, 'REQUIRES', precondition='已审核')])
    f.prepare()
    return f


def measure(f, strategy, source, repeats=7):
    times = []
    for _ in range(repeats):
        start = perf_counter()
        text, summary, groups = pipeline.run(SimpleNamespace(**{**vars(f.args), 'strategy': strategy,
                                             'source_root': f.root if source else None}), return_groups=True)
        times.append((perf_counter()-start)*1000)
    entries = [row for group in groups.values() for _, _, row in group]
    ids = {r.code_node_id for r in entries}
    ranked = [i for i, _ in summary['shortlist']]
    hits = ids & RELATED
    return dict(unique=len(ids), hits=len(hits), precision5=len(set(ranked[:5]) & RELATED)/5,
                precision10=len(set(ranked[:10]) & RELATED)/10, recall=round(len(hits)/len(RELATED), 4),
                unrelated=len(ids - RELATED), coverage=sum(bool(ids & group) for group in FEATURES.values()),
                missed_calls=len(REGRESSION - {r.code_node_id for r in entries if r.call_chain_regression}),
                duplicates=len(entries)-len(ids), median_ms=round(median(times), 3),
                missed=sorted(RELATED-ids), shortlist=ranked, business=[i for i, _, _ in groups['同类缺陷候选']])


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--top-m', type=int, default=10, choices=(10, 20))
    options = parser.parse_args()
    with TemporaryDirectory() as directory:
        fixture = labelled(Path(directory).resolve())
        fixture.args.top_m = options.top_m
        for source in (False, True):
            for strategy in ('legacy', 'fusion'):
                print('source' if source else 'graph', strategy, json.dumps(measure(fixture, strategy, source)))
