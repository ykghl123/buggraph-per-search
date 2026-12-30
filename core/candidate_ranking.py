"""Merge bounded functional and code evidence before imposing per-feature quotas."""
from collections import Counter, defaultdict
from pathlib import Path
import re

from .business_relations import transfer_relation
from .expansion import A, B, C, D, COMMON
from .feature_expansion import expand_features, extend
from .feature_mapping import citation, relevance, walk
from .graph import HIERARCHY, _code, tokens
from .models import UNKNOWN
from .recall import recalled

FUNCTION = 'BUSINESS_FEATURE'


_WRITE = re.compile(r'(?:(?:this|self)\.)?([a-zA-Z_$][\w$]*)\s*=(?!=)\s*(true|false|True|False)\s*;?')


def _writes(method):
    # Only literal assignments count. A boolean check, filter or fallback is not an overwrite.
    lines = method['lines']
    if not lines:
        return
    source = _code('\n'.join(lines.values()), Path(method['path']).suffix)
    for n, text in zip(lines, source.split('\n'), strict=True):
        match = _WRITE.fullmatch(text.strip())
        if match and n in method['evidence_lines']:
            yield n, match[1], match[2].lower() == 'true'


def _compare_writes(method, writes) -> dict | None:
    if not writes or not any(name in method['features'] for name in writes):
        return None
    matches = [(n, name, value) for n, name, value in _writes(method) if name in writes]
    if not matches:
        return None
    kinds = {value in writes[name] for _, name, value in matches}
    kind = 'mixed' if len(kinds) > 1 else 'same' if True in kinds else 'opposite'
    return dict(kind=kind, lines=[n for n, _, _ in matches], fields=sorted({s for _, s, _ in matches}))


def _code_routes(g, anchors, depth, features, limit):
    for i in anchors:
        for direction in ('out', 'in'):
            for ids, refs in walk(g, i, {'CALLS'}, direction, depth, include_pending=g.fusion):
                if refs:
                    yield A, g.path(ids, refs)
        for j, k in g.neighbors(i, {'SHARES_FIELD', 'OVERRIDES'}):
            yield D if g.edges[k]['type'] == 'SHARES_FIELD' else C, g.path([i, j], [k])
        for node, k in g.neighbors(i, {'ACCEPTS', 'RETURNS', 'INSTANTIATES', 'DEFINES_METHOD', 'CALLS'}):
            kind = g.edges[k]['type']
            if kind == 'DEFINES_METHOD':
                outgoing, channel = {'DEFINES_METHOD'}, C
            elif kind == 'CALLS':
                if g.edges[k]['from_id'] != i:
                    continue
                outgoing, channel = {'CALLS'}, A
            else:
                outgoing, channel = {'ACCEPTS', 'RETURNS', 'INSTANTIATES'}, D
            links = g.neighbors(node, outgoing, 'out' if channel == C else 'in')
            if g.fusion and len(links) > 100:
                g.clipped_nodes.add(node)
            if len(links) <= 100:
                for j, h in links:
                    yield channel, g.path([i, node, j], [k, h])
        base = features[i]
        clones = []
        for j in g.usable:
            target = g.methods[j]['features']
            shared = base & target
            if len(shared) >= 2:
                clones.append((relevance(base, target), j, shared))
        if g.fusion and len(clones) > limit + len(anchors):
            g.clipped['clones'] += len(clones) - limit - len(anchors)
        for score, j, shared in sorted(clones, reverse=True)[:limit + len(anchors)]:
            if score >= .2:
                yield B, g.path([i, j], [None], dict(kind='shared_tokens', tokens=sorted(shared)[:12]))


def rank(g, seed, loc, profile, project):
    anchors = set(profile['anchors'])
    routes = expand_features(g, loc['feature_mapping'], project)
    paths = defaultdict(lambda: defaultdict(list))
    contexts = defaultdict(dict)
    features = {i: g.methods[i]['features'] - COMMON for i in anchors}
    query = tokens(seed.title + ' ' + seed.description + ' ' + profile.get('code_mechanism', ''))
    focus = set(profile.get('static_feature_queries', []))
    writes = defaultdict(set)
    for r in loc['roots']:
        m = g.methods[r['code_node_id']]
        for line, name, value in _writes(m):
            if line in r['evidence_lines']:
                writes[name].add(value)
        focus.update(t for t in features[r['code_node_id']] if len(t) >= 3 and
                     any(t in m['lines'][n] for n in r['evidence_lines'][:30]))
    for j, key, context in feature_hits(g, routes, anchors, query, project):
        if key not in contexts[j] or context['weight'] > contexts[j][key]['weight']:
            contexts[j][key] = context
    return _legacy_rank(g, loc, profile, project, anchors, routes, paths, contexts, features, focus, writes)


def feature_hits(g, routes, anchors, query, project):
    """Emit every applicable path, before legacy context ranking or method quotas."""
    for route in routes:
        f = route['feature']['id']
        evidence = route.get('business_evidence', [])
        target_cites = [row for relation in evidence[-1:] for row in relation['evidence']
                        if row.get('side') == 'target']
        transfer = any(transfer_relation(row) for row in evidence)
        for ids, refs in walk(g, f, HIERARCHY, 'out', 12):
            if project.business_relations and any('Feature' in g.nodes[n]['labels'] for n in ids[1:]):
                continue
            doc = ids[-1]
            if doc not in g.cross:
                continue
            rule = citation(g, doc)
            if project.business_relations and rule['status'] in ('rejected', 'denied'):
                continue
            rule_score = relevance(query, tokens(rule['text']))
            cited_rule = any(rule['path'] == row.get('document_id') and rule['line'] == row.get('line') and
                             ((row.get('stable_key') and row['stable_key'] == rule['stable_key']) or
                              (rule['text'] and rule['text'] in row.get('text', ''))) for row in target_cites)
            for j, k, confidence in g.bounded(doc, g.cross[doc]):
                if j in anchors or j not in g.usable:
                    continue
                props = g.edges[k]['properties']
                if project.business_relations and props.get('match_strategy') == 'FIELD_OPERATION':
                    proof = props.get('evidence', {})
                    # One field-name hit is not independent business evidence. Code channels remain available.
                    if isinstance(proof, dict) and isinstance(terms := proof.get('shared_terms'), list) and len(terms) < 2:
                        continue
                path = extend(route['path'], g.path(ids + [j], refs + [k]))
                weight = route['score'] * confidence * (1 + rule_score)
                if project.business_relations:
                    # A match to a different requirement under the same feature is not the cited contract.
                    weight *= 1.2 if cited_rule else .62 + .38 * rule_score
                if k in g.pending:
                    weight *= .6
                key = (f, transfer and cited_rule)
                context = dict(feature=route['feature'], rule=rule, relation=route['relation'],
                               weight=weight, path=path, rule_score=rule_score)
                if evidence:
                    context.update(business_evidence=evidence, target_rule_cited=cited_rule)
                yield j, key, context


def _legacy_rank(g, loc, profile, project, anchors, routes, paths, contexts, features, focus, writes):
    chosen_context = {}
    for j, matches in contexts.items():
        ordered = sorted(matches.items(), key=lambda item: (-item[1]['weight'], item[0]))
        chosen = ordered[:3]
        if not any(key[1] for key, _ in chosen):
            supporting = next((item for item in ordered[3:] if item[0][1]), None)
            if supporting:
                chosen[-1] = supporting
        chosen_context[j] = [c for _, c in chosen]
        paths[j][FUNCTION] = [c['path'] for c in chosen_context[j]]
    for channel, path in _code_routes(g, sorted(anchors), project.call_depth, features, project.top_m):
        i = path['nodes'][-1]
        if i in g.usable and i not in anchors and len(paths[i][channel]) < 3:
            paths[i][channel].append(path)
    ranked = []
    for i, bucket in paths.items():
        m = g.methods[i]
        target = m['features'] - COMMON
        context = chosen_context.get(i, [])
        main = context[0] if context else {}
        shared = sorted(focus & target)
        similarity = max(relevance(target, source) for source in features.values())
        components = dict(function=.25 * min(1., main.get('weight', 0)),
                          mechanism=.25 * relevance(focus, target),
                          rule=.2 * main.get('rule_score', 0),
                          fields=.15 * min(1., len(shared) / 3 + (D in bucket) * .4),
                          code=.1 * similarity,
                          evidence=.05 * min(1., len(bucket) / 2))
        if g.source_root is None:
            # A method name is not evidence of a common implementation mechanism.
            del components['mechanism'], components['fields']
            components['name'] = components.pop('code')
        if any(k in bucket for k in (A, C, D)):
            components['structural'] = .08
        comparison = _compare_writes(m, writes)
        if comparison:
            components['literal_write'] = {'same': .2, 'opposite': -.12, 'mixed': 0.}[comparison['kind']]
        ranked.append(dict(code_node_id=i, write_comparison=comparison, channels=sorted(bucket),
                           score=round(sum(components.values()), 6), score_components=components,
                           graph_paths=dict(bucket), matched_terms=shared[:15],
                           business_context=[{k:v for k,v in c.items() if k != 'path'} for c in context],
                           candidate_type='BUSINESS_CANDIDATE' if context else 'CODE_CANDIDATE'))
    ranked.sort(key=lambda row: (-row['score'], row['code_node_id']))
    selected, counts = [], Counter()
    for first_pass in (True, False):
        for row in ranked:
            if len(selected) >= project.top_m:
                break
            ctx = row['business_context']
            key = ctx[0]['feature']['id'] if ctx else None
            if first_pass and (key is None or counts[key]):
                continue
            if row in selected or (key is not None and counts[key] >= project.methods_per_feature):
                continue
            selected.append(row)
            counts[key] += 1
    selected.sort(key=lambda row: (-row['score'], row['code_node_id']))
    stats = {k:dict(recalled=sum(k in c['channels'] for c in ranked),
                    selected=sum(k in c['channels'] for c in selected)) for k in [FUNCTION, A, B, C, D]}
    selected = [recalled(g, profile.get('seed_id', UNKNOWN), row) for row in selected]
    return dict(methods_scanned=len(g.methods), unique_recalled=len(paths), stats=stats, candidates=selected,
                confirmed_roots=[dict(code_node_id=r['code_node_id'], evidence_lines=r['evidence_lines'])
                                 for r in loc['roots']],
                source_features=[m['feature'] for m in loc['feature_mapping']], feature_routes=routes)
