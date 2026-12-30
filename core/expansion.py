"""Five impact channels. Only actual relationships carry edge indices."""

from collections import Counter, defaultdict
from math import log1p

from .graph import ACCESSOR, DEFINES, tokens
from .models import UNKNOWN
from .recall import recalled


A = 'REVERSE_CALL_SHARED_UTIL'
B = 'STATIC_PATTERN_CLONE'
C = 'SIBLING_AND_SYMMETRY'
D = 'ENTITY_DATA_FLOW'
E = 'PRD_RULE_LATERAL'
WEIGHTS = {A: 1., B: .85, C: .55, D: .8, E: .65}
COMMON = {
    'public', 'private', 'static', 'return', 'final', 'void', 'this', 'new', '0', '1',
    'true', 'false', 'null', 'int', 'String', 'def', 'self', 'cls', 'True', 'False', 'None',
}


def _calls(g, roots, emit):
    contexts = []
    for root in roots:
        contexts.append(([root], []))
        for ids, refs in g.walk(root, {'CALLS'}, 1, 'in'):
            if ids[-1] in g.usable:
                contexts.append((ids, refs))
        # Reverse callers of the root, or consumers of one of its callees.
        for prefix, steps in [([root], []), *g.walk(root, {'CALLS'}, 1, 'out')]:
            if prefix[-1] not in g.usable:
                continue
            for ids, refs in g.walk(prefix[-1], {'CALLS'}, 3, 'in'):
                emit(A, prefix + ids[1:], steps + refs)
    return contexts


def _clones(g, roots, eligible, query, emit):
    counts = Counter(t for m in g.methods.values() for t in m['features'])
    for root in roots:
        # Queries are literal feature names, never patterns or expressions.
        base = (g.methods[root]['features'] | query) - COMMON
        for j in eligible:
            matched = base & g.methods[j]['features']
            if (any('.' in t for t in matched) or
                    (len(matched) >= 2 and any(counts[t] <= len(g.methods) // 3 for t in matched))):
                emit(B, [root, j], [None], dict(kind='shared_tokens', tokens=sorted(matched)))


def _siblings(g, contexts, eligible, emit):
    names = {j: tokens(m['name']) for j, m in g.methods.items()} if g.pairs else {}
    for prefix, steps in contexts:
        i = prefix[-1]
        method = g.methods[i]
        for ids, refs in g.walk(i, {'OVERRIDES'}, 2):
            emit(C, prefix + ids[1:], steps + refs)
        for owner, edge in g.neighbors(i, DEFINES, 'in'):
            for ids, refs in [([owner], []), *g.walk(owner, {'IMPLEMENTS', 'INHERITS'}, 2)]:
                for j, k in g.neighbors(ids[-1], DEFINES, 'out'):
                    emit(C, prefix + ids + [j], steps + [edge] + refs + [k])
        for j in eligible:
            other = g.methods[j]
            if method['package'] == other['package'] and method['owner'] != other['owner']:
                emit(C, prefix + [j], steps + [None], dict(kind='same_package', package=method['package']))
            for a, b in g.pairs:
                if (a in names[i] and b in names[j]) or (b in names[i] and a in names[j]):
                    emit(C, prefix + [j], steps + [None], dict(kind='action_pair', pair=[a, b]))


def _entities(g, contexts, eligible, emit):
    relations = {'ACCEPTS', 'RETURNS', 'INSTANTIATES'}
    entities = {name for n in g.nodes.values() if 'Class' in n['labels']
                and isinstance(name := n['properties'].get('name'), str)}
    for prefix, steps in contexts:
        i = prefix[-1]
        for obj, k in g.neighbors(i, relations, 'out'):
            for j, link in g.neighbors(obj, relations, 'in'):
                emit(D, prefix + [obj, j], steps + [k, link])
        # Trivial accessors may be intermediate nodes even when not candidates.
        for field, k in g.neighbors(i, {'CALLS'}, 'out'):
            if field not in g.methods or not ACCESSOR.match(g.methods[field]['name']):
                continue
            for j, link in g.neighbors(field, {'CALLS'}, 'in'):
                emit(D, prefix + [field, j], steps + [k, link])
        common = entities & g.methods[i]['features']
        if common:
            for j in eligible:
                shared = common & g.methods[j]['features']
                if shared:
                    emit(D, prefix + [j], steps + [None], dict(kind='shared_type_reference', types=sorted(shared)))


def _lateral(g, doc):
    if not g.fusion:
        yield from g.walk(doc, {'VERIFIES', 'REFERENCES_CASE', 'CONTAINS_CASE', 'CONTAINS_REQUIREMENT'}, 2)
    neighbors = g.recall_neighbors if g.fusion else g.neighbors
    visited = set()
    for a, k in neighbors(doc, {'HAS_CANDIDATE'}, 'out'):
        kinds = {'CONSTRAINS', 'REQUIRES', 'DEPENDS_ON'} | ({'VERIFIES'} if g.fusion else set())
        for b, link in neighbors(a, kinds):
            if g.fusion:
                key = (k, link)
                if key in visited:
                    continue
                if len(visited) >= 512:
                    g.clipped_nodes.add(doc)
                    return
                visited.add(key)
            for owner, h in neighbors(b, {'HAS_CANDIDATE'}, 'in'):
                yield [doc, a, b, owner], [k, link, h]


def _rules(g, rules, emit):
    for doc in sorted(map(int, rules)):
        for ids, refs in _lateral(g, doc):
            if ids[-1] not in g.docs:
                continue
            # Keep reviewed and pending alternatives separate, even for the same endpoints.
            links = defaultdict(list)
            for j, k, _ in g.cross.get(ids[-1], ()):
                links[j, k in g.pending].append(k)
            for (j, _), keys in links.items():
                for suffix, extra in [([j], []), *g.walk(j, {'CALLS'}, 1)]:
                    emit(E, ids + suffix, refs + [keys[0]] + extra, parallel=(len(refs), keys[1:]))


def _rank(g, routes, limit):
    candidates = []
    for j, bucket in routes.items():
        channels = sorted(bucket)
        similar = bool({A, B, C} & bucket.keys())
        latent = bool({D, E} & bucket.keys())
        kind = 'BOTH' if similar and latent else 'SIMILAR_CANDIDATE' if similar else 'LATENT_CANDIDATE'
        score = sum(
            WEIGHTS[t] / (1 + .12 * (min(p['hops'] for p in bucket[t]) - 1)) + .04 * log1p(len(bucket[t]))
            for t in channels
        )
        candidates.append(dict(code_node_id=j, channels=channels, graph_paths=dict(bucket),
                               candidate_type=kind, score=round(score, 5)))
    candidates.sort(key=lambda c: (-c['score'], c['code_node_id']))
    selected = candidates[:limit]
    stats = {}
    for channel in [A, B, C, D] + ([E] if g.docs else []):
        found = [c for c in candidates if channel in c['channels']]
        stats[channel] = dict(recalled=len(found), selected=sum(channel in c['channels'] for c in selected),
                              classes=sorted({g.methods[c['code_node_id']]['owner'] for c in found}))
    return dict(methods_scanned=len(g.methods), unique_recalled=len(candidates), stats=stats, candidates=selected)


def expand(g, loc, profile, limit):
    """Rank non-anchor methods; stats count all recalled nodes before limiting."""
    if type(limit) is not int or limit < 0:
        raise ValueError('Expected a non-negative candidate limit')
    anchors = tuple(profile.get('anchors', ()))
    if any(type(i) is not int or i not in g.methods for i in anchors):
        raise ValueError('Expected method IDs in anchors')
    roots = sorted(set(anchors))
    eligible = g.usable.difference(roots)
    routes = defaultdict(lambda: defaultdict(list))

    def emit(channel, ids, refs, reason=None, *, parallel=None):
        j = ids[-1]
        if j not in eligible or (channel != E and len(set(ids)) != len(ids)):
            return
        path = g.path(ids, refs, reason)
        if parallel is not None:
            step, edges = parallel
            path['steps'][step]['parallel_edges'] = edges
        paths = routes[j][channel]
        if path not in paths:
            paths.append(path)

    targets = sorted(eligible)
    contexts = _calls(g, roots, emit)
    _clones(g, roots, targets, set(profile.get('static_feature_queries', ())), emit)
    _siblings(g, contexts, targets, emit)
    _entities(g, contexts, targets, emit)
    _rules(g, loc.get('rules', {}), emit)
    ranked = _rank(g, routes, limit)
    ranked['candidates'] = [recalled(g, profile.get('seed_id', UNKNOWN), row) for row in ranked['candidates']]
    return ranked
