"""Feature expansion over the PRD hierarchy, with explicit vs inferred paths."""
from collections import deque

from .business_relations import KINDS, relation_details, transfer_relation
from .feature_mapping import citation, owner, relevance, walk
from .graph import HIERARCHY, PARENT, SEMANTIC, tokens

_FACTORS = {'SHARES_RULE': .97, 'PARALLEL_WITH': .91, 'SIMILAR_TO': .79,
            'SHARES_ENTITY': .62, 'SYMMETRIC_WITH': .78, 'APPLIES_TO': .72, 'USES_FIELD': .63}


def extend(path, suffix):
    if path['nodes'][-1] != suffix['nodes'][0]:
        raise ValueError('断开的功能路径')
    return dict(nodes=path['nodes'] + suffix['nodes'][1:], steps=path['steps'] + suffix['steps'],
                hops=path['hops'] + suffix['hops'], unreviewed=path['unreviewed'] or suffix['unreviewed'])


def _related(g, feature, features, enhanced):
    for parent, k in g.neighbors(feature, PARENT, 'in'):
        if enhanced and parent in features:
            path = g.path([feature, parent], [k])
            yield 'PARENT_OF:PARENT', .68, path, relation_details(g, k, True)
        for sibling, h in g.neighbors(parent, PARENT, 'out'):
            if sibling != feature and sibling in features:
                yield 'SIBLING', .64, g.path([feature, parent, sibling], [k, h]), None
    if enhanced:
        for child, k in g.neighbors(feature, PARENT, 'out'):
            if child in features:
                yield 'PARENT_OF:CHILD', .73, g.path([feature, child], [k]), relation_details(g, k, False)
    for ids, refs in walk(g, feature, HIERARCHY, 'out', 12):
        if enhanced and any(i in features for i in ids[1:]):
            continue
        for target, k in g.neighbors(ids[-1], SEMANTIC):
            edge = g.edges[k]
            kind = edge['type']
            relation = kind
            if kind in {'DEPENDS_ON', 'AFFECTS'}:
                upstream = (kind == 'DEPENDS_ON') == (edge['to_id'] == target)
                relation += ':UPSTREAM' if upstream else ':DOWNSTREAM'
            up, keys = owner(g, target)
            detail = relation_details(g, k, edge['from_id'] != ids[-1]) if enhanced else None
            factor = _FACTORS.get(kind, .9) if enhanced else .9
            if detail and detail['confidence'] is not None and kind in KINDS:
                factor *= .65 + .35 * detail['confidence']
            yield relation, factor, g.path(ids + up, refs + [k] + keys), detail


def _terms(g, feature):
    p = citation(g, feature)
    name = tokens(p['name'])
    behavior = set()
    for ids, _ in walk(g, feature, HIERARCHY, 'out', 12):
        if ids[-1] in g.docs:
            behavior.update(tokens(g.docs[ids[-1]][:250]))
    return name, behavior


def expand_features(g, mappings, project):
    features = {i for i, node in g.nodes.items() if 'Feature' in node['labels']}
    enhanced = project.business_relations
    terms = {} if enhanced else {i: _terms(g, i) for i in features}
    best = {}

    def record(path, reason, score, evidence):
        end = path['nodes'][-1]
        # Preserve a grounded transfer path even if this target also mapped directly to the seed.
        transfer = any(transfer_relation(row) for row in evidence)
        key = (path['nodes'][0], end, transfer)
        if g.fusion:
            key = (*key, tuple(path['nodes']), tuple(s.get('edge_index') for s in path['steps']))
        if key not in best or score > best[key]['score']:
            best[key] = dict(feature=citation(g, end), path=path, relation=reason, score=score)
            if enhanced:
                best[key]['business_evidence'] = evidence

    for mapping in mappings:
        start = mapping['feature']['id']
        initial = mapping['path']
        weight = mapping['score']
        record(initial, 'SAME_FEATURE', weight, [])
        queue = deque([(initial, 0, weight, [])])
        visited = {start}
        while queue:
            path, depth, score, evidence = queue.popleft()
            if depth == project.feature_depth:
                continue
            hops = _related(g, path['nodes'][-1], features, enhanced)
            if enhanced:
                hops = sorted(hops, key=lambda h: (-h[1] * (.8 if h[2]['unreviewed'] else 1.), h[0], h[2]['nodes']))
                if g.fusion and len(hops) > 24:
                    g.clipped_nodes.add(path['nodes'][-1])
                hops = hops[:24]
            if g.fusion and len(visited) >= 512:
                g.clipped_nodes.add(start)
                break
            for relation, factor, hop, detail in hops:
                end = hop['nodes'][-1]
                if end == start or end in path['nodes']:
                    continue
                continued = extend(path, hop)
                value = score * factor * (.8 if hop['unreviewed'] else 1.)
                business = evidence + ([detail] if detail else [])
                record(continued, relation, value, business)
                # Similarity or shared scope is not transitive; keep composed routes as recall only.
                if end not in visited:
                    visited.add(end)
                    queue.append((continued, depth + 1, value, business))
        if start not in terms:
            continue
        name, behavior = terms[start]
        for other, (n, b) in terms.items():
            if start == other:
                continue
            title_score, body_score = relevance(name, n), relevance(behavior, b)
            if not ((len(name & n) >= 2 and title_score >= .35) or (len(behavior & b) >= 6 and body_score >= .42)):
                continue
            kind = 'SIMILAR_FEATURE' if title_score >= body_score else 'SIMILAR_BEHAVIOR'
            overlap = sorted((name & n) or (behavior & b))[:10]
            hop = g.path([start, other], [None], dict(kind=kind, tokens=overlap))
            record(extend(initial, hop), kind, weight * .55 * max(title_score, body_score), [])
    ranked = sorted(best.values(), key=lambda r: (-r['score'], r['feature']['id']))
    chosen = []
    for r in ranked:
        if r['feature']['id'] not in chosen and len(chosen) < project.feature_limit:
            chosen.append(r['feature']['id'])
    result = [r for r in ranked if r['feature']['id'] in chosen]
    if g.fusion:
        g.clipped['features'] += len(ranked) - min(len(result), 512)
    return result[:512] if g.fusion else result
