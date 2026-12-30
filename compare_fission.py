"""Local static-only fixtures. No business method or repair is executed."""
import json
from pathlib import Path
from statistics import median
import sys
from tempfile import TemporaryDirectory
from time import perf_counter
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent))
from compare_strategies import Fixture, edge
from core import pipeline


# Directed PRD links; labels include only the intended methods, not name-only noise.
CASES = {
    'chain': ([(1, 2), (2, 3), (3, 4)], {2, 3, 4}),
    'diamond': ([(1, 2), (1, 3), (2, 4), (3, 4)], {2, 3, 4}),
    'mixed': ([(1, 2), (1, 3), (3, 4)], {2, 3, 4, 5, 6}),
}


def fixture(root, name):
    """Build a benchmark fixture and return it with its expected hits.

    Args:
        root: Directory for generated sources.
        name: Benchmark case selecting graph links and labels.
    """
    f = Fixture(root)
    links, labels = CASES[name]
    fields = ('origin', 'amber', 'birch', 'coral')
    for i, field in enumerate(fields, 1):
        body = f'return {field} == null ? true : {field};'
        f.method(i, ('submitOrder', 'revise', 'dispatch', 'importer')[i-1], body, param='Boolean ' + field)
        text = field + ' 默认关闭'
        f.rule(100+i, text, i, review_status='approved', match_strategy='MODEL_CITATION',
               prd_node_id=100+i, code_node_id=i,
               evidence=dict(text=text, prd_line=100+i, path=f'shop/M{i}.java', line=3, code=body))
    f.relations.extend(edge(100+a, 100+b, 'REQUIRES') for a, b in links)
    if name == 'mixed':
        for i, method in ((5, 'portal'), (6, 'batch')):
            f.method(i, method, 'return revise(enabled);')
            f.code.append(edge(i, 2, 'CALLS'))
    f.method(7, 'submitOrderLog')
    f.args.source_root = root
    f.args.feature_depth = 1
    f.args.fission_mode = 'exploratory'
    f.prepare()
    return f, labels


def measure(f, labels, rounds, repeats=7):
    """Measure candidate coverage, duplication and median runtime.

    Args:
        f: Prepared benchmark fixture.
        labels: Expected method IDs.
        rounds: Requested fission rounds per run.
        repeats: Number of timed runs.
    """
    if repeats < 1:
        raise ValueError('repeats must be positive')
    args = SimpleNamespace(**vars(f.args), fission_rounds=rounds)
    times = []
    for _ in range(repeats):
        start = perf_counter()
        _, result, groups = pipeline.run(args, return_groups=True)
        times.append((perf_counter() - start) * 1000)
    trace = result['fission']
    entries = [row for items in groups.values() for _, _, row in items]
    methods = {r.code_node_id for r in entries}
    seen, new_related = set(), []
    for turn in trace['rounds']:
        related = {trace['methods'][k] for k in turn['new']} & labels
        new_related.append(len(related - seen))
        seen.update(related)
    return dict(rounds=rounds, actual=len(trace['rounds']), related=sorted(methods & labels),
                new_related=new_related,
                repeated_hits=trace['duplicate_hits'],
                duplicates=len(entries) - len({r.cross_id for r in entries}),
                interference=len(methods - labels), median_ms=round(median(times), 3),
                stop=trace['stop'], confirmed=trace['confirmed_bugs'])


if __name__ == '__main__':
    for case in CASES:
        with TemporaryDirectory() as tmp:
            sample, labels = fixture(Path(tmp).resolve(), case)
            for depth in (1, 2, 3):
                print(case, json.dumps(measure(sample, labels, depth)))
