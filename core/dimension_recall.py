"""Classify existing routes and fill only gaps in contract and implementation coverage."""
from itertools import chain, islice

from . import gap_recall
from .candidate_ranking import _code_routes
from .expansion import C, E, COMMON, _clones, _entities, _lateral
from .feature_mapping import walk
from .graph import CROSS, DEFINES, SEMANTIC, tokens
from .inputs import pending
from .leads import similarities


CASES = {'VERIFIES', 'REFERENCES_CASE', 'CONTAINS_CASE', 'EXERCISES'}
RELATED = SEMANTIC | {'CONSTRAINS', 'REQUIRES', 'CONTAINS_REQUIREMENT'} | (CASES - CROSS)
IMPLEMENTATION = {'OVERRIDES', 'IMPLEMENTS'}
DIMENSIONS = tuple(f'F{i}' for i in range(1, 8))


def describe(g, path):
    """Annotate copies only. Keep the input graph and its edge offsets unchanged."""
    nodes = path['nodes']
    unreviewed = path['unreviewed'] or any(pending(g.nodes[n]['properties']) for n in nodes)
    steps, inferred = [], False
    for step in path['steps']:
        if 'inferred' in step:
            inferred = True
            steps.append(step)
            continue
        edge = g.edges[step['edge_index']]
        props = edge['properties']
        inferred |= bool(props.get('inferred') or props.get('extraction_method') in
                         ('semantic_inference', 'citation_heuristic') or props.get('match_strategy') in
                         ('LEXICAL_SYMBOL', 'CALL_PROPAGATION', 'FIELD_OPERATION'))
        unreviewed |= bool(pending(props) or props.get('pending'))
        details = {k: props[k] for k in ('match_strategy', 'confidence', 'arguments', 'args', 'parameters',
                   'parameter_mapping', 'precondition', 'condition', 'scope', 'trigger_condition') if k in props}
        steps.append(dict(step, **details))
    return dict(path, steps=steps, inferred=inferred, unreviewed=bool(unreviewed))


def call_direction(path):
    steps = path['steps']
    if not steps or not all(s.get('type') == 'CALLS' and s['reverse'] == steps[0]['reverse'] for s in steps):
        return None
    return '上游调用' if steps[0]['reverse'] else '下游依赖'


def _implementations(g, root):
    for parent, k in g.recall_neighbors(root, IMPLEMENTATION):
        kind = g.edges[k]['type']
        yield g.path([root, parent], [k])
        for j, h in g.recall_neighbors(parent, {kind}, 'in'):
            if j != root:
                yield g.path([root, parent, j], [k, h])
    # Class-level links need the same method contract, not every sibling method.
    method = g.methods[root]
    for owner, k in g.recall_neighbors(root, DEFINES, 'in'):
        for ids, refs in walk(g, owner, {'IMPLEMENTS', 'INHERITS'}, 'both', 2, include_pending=True):
            if not refs:
                continue
            for j, h in g.recall_neighbors(ids[-1], DEFINES, 'out'):
                target = g.methods.get(j)
                if target and target['name'] == method['name'] and target['param_types'] == method['param_types']:
                    yield g.path([root, *ids, j], [k, *refs, h])


def _contracts(g, root, depth, rule_edges=None):
    remaining = 8192
    for doc, start in g.recall_neighbors(root, CROSS, 'in'):
        if rule_edges is not None and start not in rule_edges:
            continue
        routes = walk(g, doc, RELATED, 'both', depth, include_pending=True)
        for ids, refs in chain(routes, _lateral(g, doc)):
            if not remaining:
                g.clipped['contract_routes'] += 1
                return
            remaining -= 1
            if len(set(ids)) != len(ids):
                continue
            case = any({'AcceptanceCase', 'Case', 'Scenario'}.intersection(g.nodes[n]['labels']) for n in ids)
            for j, end in g.recall_neighbors(ids[-1], CROSS, 'out'):
                keys = [start, *refs, end]
                acceptance = case or any(g.edges[k]['type'] in CASES for k in keys)
                channel = 'F6' if acceptance else 'F5' if refs else 'F4'
                yield channel, g.path([root, *ids, j], keys)


def bounded(g, items, label, limit=8192):
    iterator = iter(items)
    yield from islice(iterator, limit)
    if next(iterator, None) is not None:
        g.clipped[label] += 1


def collect(g, roots, project, pool, *, text=False, query=None):
    common = COMMON | {'boolean', 'Boolean', 'long', 'short', 'double', 'float', 'byte', 'char', 'Object'}
    features = {i: g.methods[i]['features'] - common for i in roots}
    contexts = [([i], []) for i in roots]
    for root in roots:
        # The call walk already covers F1/F3 and the deeper regression envelope.
        routes = _code_routes(g, [root], project.call_depth, features, 512)
        for channel, path in bounded(g, routes, 'code'):
            steps = path['steps']
            if len(steps) == 1 and steps[0].get('type') == 'OVERRIDES':
                continue  # F2 also traverses the common parent
            direction = call_direction(path)
            if direction and len(steps) == 1:
                channel = 'F1' if steps[0]['reverse'] else 'F3'
                if channel == 'F1' and path['nodes'][-1] in g.usable:
                    contexts.append((path['nodes'], [steps[0]['edge_index']]))
            pool.offer(channel, path)
        for path in bounded(g, _implementations(g, root), 'implementations'):
            pool.offer('F2', path)
        for channel, path in bounded(g, _contracts(g, root, project.feature_depth, pool.rule_edges), 'contracts'):
            pool.offer(channel, path)
        for label, route in bounded(g, similarities(g, root), 'similarities', 512):
            pool.offer(label, g.path(list(route.nodes), [None], dict(kind=route.kinds[0])))
    gap_recall.collect(g, roots, project, pool)
    if not text:
        return
    targets = list(bounded(g, sorted(g.usable.difference(roots)), 'text_targets', 4096))
    counts = {}

    def emit(channel, ids, refs, reason=None):
        if len(set(ids)) == len(ids):
            count = counts.get(channel, 0)
            if count >= 8192:
                if count == 8192:
                    g.clipped['text_' + channel] += 1
                counts[channel] = count + 1
                return
            counts[channel] = count + 1
            pool.offer('TEXT:' + channel, g.path(ids, refs, reason))

    _clones(g, roots, targets, query or set(), emit)
    for prefix, keys in bounded(g, contexts, 'text_context', 32):
        i = prefix[-1]
        for j in targets:
            if (g.methods[i]['package'] == g.methods[j]['package'] and
                    g.methods[i]['owner'] != g.methods[j]['owner']):
                emit(C, prefix + [j], keys + [None], dict(kind='same_package', package=g.methods[i]['package']))
        if keys:
            for path in bounded(g, _implementations(g, i), 'text_implementation', 512):
                emit(C, prefix + path['nodes'][1:], keys + [s['edge_index'] for s in path['steps']])
    _entities(g, contexts[:32], targets, emit)
    # Text-only hypotheses can have a relevant target clause without any edge to the seed.
    for doc in bounded(g, sorted(g.docs), 'text_docs'):
        overlap = (query or set()) & tokens(g.docs[doc])
        if len(overlap) >= 2:
            for j, k, _ in g.bounded(doc, g.cross.get(doc, [])):
                for root in roots:
                    emit(E, [root, doc, j], [None, k], dict(kind='query_overlap', tokens=sorted(overlap)[:10]))
