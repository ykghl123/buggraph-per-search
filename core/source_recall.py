"""Local Java recall. Observations are not graph edges or verified contracts."""
from collections import defaultdict
import re

from . import source_analysis
from .rule_validation import parse


GENERIC = {'id', 'name', 'type', 'status', 'state', 'value', 'data', 'result', 'flag', 'enabled', 'size',
           'list', 'items', 'count', 'code', 'ok', 'out', 'input', 'output', 'request', 'response'}
PRIMITIVES = {'Boolean', 'String', 'Integer', 'Long', 'Object', 'List', 'Set', 'Map', 'Collection', 'Optional'}


def _signals(g, a):
    method = g.methods[a.node]
    header = source_analysis._JAVA.sub(' ', '\n'.join(method['lines'].values())).split('{', 1)[0]
    header = ' '.join(header.split())
    header = re.sub(r'@\w+(?:\.\w+)*\s*', '', header).split(' throws ', 1)[0]
    owners = {name: typ for typ, name in re.findall(r'([A-Z][\w.]*(?:<[^()]+?>)?)\s+(\w+)\s*(?=[,)])', header)}
    contracts = set(re.findall(r'\b[A-Z]\w*', header)) - PRIMITIVES - {method['name']}
    contracts.difference_update(a.params)
    contracts.update(t for t in method['param_types'] if t and t[0].isupper() and t not in PRIMITIVES)
    owners['this'] = method['owner'] or method['path']
    fields, states, shapes, collections = defaultdict(set), set(), set(), set()
    for f in a.facts:
        kind = f['kind']
        for ref in f['fields'] + ([f['target']] if kind == 'write' else []):
            obj, _, name = ref.rpartition('.')
            if name.lower() in GENERIC or len(name) < 3 or name in ('return', 'true', 'false', 'null'):
                continue
            if name.isupper() and obj:
                states.add(ref)
            elif not obj and name not in a.params:
                continue
            elif not obj or obj in owners:
                fields[(owners.get(obj, ''), name)].add('write' if ref == f.get('target') else 'read')
        if kind == 'comparison':
            shapes.add('null' if f['value'] == 'null' else 'boundary' if f['value'].isdigit() else 'compare')
        elif kind == 'write':
            shapes.add('write:' + f['operator'])
        elif kind in ('if', 'ternary', 'switch'):
            shapes.add(kind)
        elif kind == 'collection':
            collections.add(f['target'].split('.')[-1])
    rules = {r['kind'] for d in g.bounded(a.node, sorted(g.rules.get(a.node, ()))) if (r := parse(g.docs[d]))}
    return contracts, fields, states, shapes, collections, rules


def collect(g, roots, pool, analyze):
    def signals(i):
        if i not in g.source_signals:
            g.source_signals[i] = _signals(g, analyze(i))
        return g.source_signals[i]

    eligible = sorted(g.usable.difference(roots), key=lambda j: (j not in pool.methods, j))
    if len(eligible) > 4096:
        g.clipped['source_methods'] += len(eligible) - 4096
    for root in roots:
        seed = analyze(root)
        if seed.gap:
            continue
        entities, fields, states, shapes, collections, rules = signals(root)
        for j in eligible[:4096]:
            target = analyze(j)
            if target.gap:
                continue
            other, reads, enums, logic, ops, target_rules = signals(j)
            shared = entities & other
            same_file = seed.path == target.path
            business = pool.has_contract(j)
            if entities and other and not shared:
                business = False
            common = [k for k in sorted(fields.keys() & reads.keys()) if k[0] or shared or business or
                      (same_file and not (entities and other))]
            hits = {}
            if common:
                hits['S1'] = [dict(entity=obj, field=name, seed=sorted(fields[obj, name]),
                                   target=sorted(reads[obj, name])) for obj, name in common[:10]]
            if states & enums:
                hits['S2'] = sorted(states & enums)
            if shared:
                hits['S3'] = sorted(shared)
            scope = bool(hits or business or same_file and not (entities and other and not shared))
            if scope and shapes & logic and (len(shapes & logic) >= 2 or common or shared or rules & target_rules):
                hits['S4'] = sorted(shapes & logic)
            if scope and collections and ops and (common or shared or business or collections & ops):
                hits['S6'] = dict(seed=sorted(collections), target=sorted(ops))
            if hits:
                differences = source_analysis.compare(seed, target)
                if differences and (shared or common or business or states & enums):
                    hits['S5'] = differences
                pool.source(root, j, hits, sorted({f['line'] for f in target.facts})[:20])
