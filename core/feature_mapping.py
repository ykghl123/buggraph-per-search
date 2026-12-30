"""Bounded reverse lookup. All paths retain the merged graph's edge offsets."""
from collections import deque
from pathlib import PurePath
import re

from .graph import CROSS, HIERARCHY, tokens
from .inputs import pending


def walk(g, start, kinds, direction, depth, limit=512, *, include_pending=False):
    """Keep a trusted alternative even when a pending shortcut arrives first."""
    queue = deque([([start], [], False)])
    seen = {(start, False)}
    neighbors = g.recall_neighbors if include_pending else g.neighbors
    while queue:
        ids, refs, weak = queue.popleft()
        yield ids, refs
        if len(refs) >= depth or len(seen) >= limit:
            continue
        for j, k in sorted(neighbors(ids[-1], kinds, direction), key=lambda p: p[1] in g.pending):
            if j in ids:
                continue
            hint = False
            if include_pending:
                props = g.edges[k]['properties']
                hint = bool(weak or k in g.pending or pending(g.nodes[j]['properties']) or
                            props.get('inferred') or props.get('pending') or
                            props.get('match_strategy') in ('LEXICAL_SYMBOL', 'CALL_PROPAGATION', 'FIELD_OPERATION') or
                            props.get('extraction_method') in ('semantic_inference', 'citation_heuristic'))
            if (j, hint) not in seen:
                seen.add((j, hint))
                queue.append((ids + [j], refs + [k], hint))
                if len(seen) >= limit:
                    if g.fusion:
                        g.clipped_nodes.add(start)
                    break
            elif include_pending and not refs:
                yield [start, j], [k]  # preserve distinct direct arguments without re-expanding


def citation(g, i):
    p = g.nodes[i]['properties']
    return dict(id=i, name=p.get('name', ''), path=p.get('path', ''), line=p.get('start_line'),
                text=p.get('source_text', '')[:400], status=p.get('review_status'), stable_key=p.get('stable_key'))


def owner(g, doc):
    for ids, refs in walk(g, doc, HIERARCHY, 'in', 12):
        if 'Feature' in g.nodes[ids[-1]]['labels']:
            return ids, refs
    return [doc], []


def relevance(a, b):
    return len(a & b) / max(1, len(a) * len(b)) ** .5


def _matches(g, root, words, depth):
    i = root['code_node_id']
    method = g.methods[i]
    if g.rules.get(i):
        for d, k in g.neighbors(i, CROSS, 'in'):
            yield 'DIRECT', 1., [i, d], [k], None
        return
    for direction in ('in', 'out'):
        for ids, refs in walk(g, i, {'CALLS'}, direction, depth):
            for d, k in g.neighbors(ids[-1], CROSS, 'in'):
                yield 'CALLS', .78 ** len(refs), ids + [d], refs + [k], None
    for file, node in g.nodes.items():
        if 'File' not in node['labels'] or node['properties'].get('path') != method['path']:
            continue
        for d, k in g.neighbors(file, {'SOURCE_EVIDENCE'}, 'in'):
            ev = g.edges[k]['properties'].get('evidence', {})
            line = ev.get('line')
            if d not in g.docs or line not in method['lines'] or not method['lines'][line]:
                continue
            if ev.get('code') and ev['code'].strip() not in method['lines'][line]:
                continue
            weight = .92 if line in root['evidence_lines'] else .65
            yield 'SOURCE_EVIDENCE', weight, [i, file, d], [None, k], dict(kind='source_line', line=line)
    for d, text in g.docs.items():
        shared = words & tokens(text)
        if len(shared) >= 3 and relevance(words, tokens(text)) >= .22:
            yield 'TEXT', .18, [i, d], [None], dict(kind='query_overlap', tokens=sorted(shared)[:10])


_VERSION = re.compile(r'(?<![\w.])v(\d+(?:\.\d+){1,3})(?![\w.])', re.I)


def _version_scope(g, seed):
    explicit = seed.expected_behavior.get('prd_version', '') if isinstance(seed.expected_behavior, dict) else ''
    versions = _VERSION.findall(' v' + explicit.strip().lstrip('vV')) if isinstance(explicit, str) else []
    versions = versions or _VERSION.findall(' '.join([seed.title, seed.description]))
    if len(set(versions)) != 1:
        return set()
    version = versions[0]
    paths = {p for i in g.docs if isinstance(p := g.nodes[i]['properties'].get('path'), str) and p}
    matches = {p for p in paths if re.search(rf'(?<![\w.])v?{re.escape(version)}(?![\w.])',
                                               PurePath(p).stem, re.I)}
    if matches:
        return matches
    # Some revisioned inputs omit the document's major version from the filename.
    _, dot, short = version.partition('.')
    abbreviated = {p for p in paths if dot and PurePath(p).stem.casefold() in {short, 'v' + short}}
    return abbreviated if len(abbreviated) == 1 else set()


def _short_values(value):
    if isinstance(value, str) and 3 <= len(value) <= 40 and not _VERSION.search(value):
        yield value.casefold()
    elif isinstance(value, dict):
        for child in value.values():
            yield from _short_values(child)
    elif isinstance(value, list):
        for child in value:
            yield from _short_values(child)


def map_features(g, loc, seed, project):
    mappings = []
    scope = _version_scope(g, seed) if project.business_relations else set()
    symptom = tokens(_VERSION.sub('', seed.title))
    specifics = set(_short_values(seed.expected_behavior)) if scope else set()
    for root in loc['roots']:
        words = tokens(' '.join([seed.title, seed.description, root['method_name'], root['root_cause_explanation']]))
        matches = list(_matches(g, root, words, project.call_depth))
        scoped = []
        if scope:
            for row in matches:
                doc = row[2][-1]
                prop = g.nodes[doc]['properties']
                if prop.get('path') in scope and row[0] != 'TEXT':
                    scoped.append(row)
            matched = {row[2][-1] for row in scoped}
            for doc, text in g.docs.items():
                prop = g.nodes[doc]['properties']
                if (doc in matched or prop.get('path') not in scope or not g.cross.get(doc) or
                        prop.get('review_status') in ('rejected', 'denied') or (
                        project.exclude_unreviewed and not project.pending_feature_hints and
                        prop.get('review_status') in ('pending', 'unreviewed'))):
                    continue
                overlap = symptom & tokens(text)
                if len(overlap) >= 3 and len(overlap) >= .35 * len(symptom):
                    exact = min(2, sum(value in text.casefold() for value in specifics))
                    scoped.append(('PRD_SCOPE_TEXT', .25 + len(overlap) / len(symptom) + .12 * exact,
                                   [root['code_node_id'], doc], [None],
                                   dict(kind='requested_prd_text', document=prop['path'], tokens=sorted(overlap)[:12])))
        best = {}
        for kind, base, ids, refs, inferred in scoped or matches:
            doc = ids[-1]
            up, keys = owner(g, doc)
            feature = up[-1]
            path = g.path(ids + up[1:], refs + keys, inferred)
            context = citation(g, feature)['name'] + ' ' + g.docs[doc]
            score = (base + relevance(words, tokens(context))) * (.8 if path['unreviewed'] else 1.)
            key = (feature, doc, tuple(refs), kind) if g.fusion else feature
            if key not in best or score > best[key]['score']:
                best[key] = dict(anchor=ids[0], feature=citation(g, feature), rule=citation(g, doc),
                                     kind=kind, score=score, path=path)
        ranked = sorted(best.values(), key=lambda m: (-m['score'], m['feature']['id']))
        take = min(64, project.feature_limit * 4) if g.fusion else 3
        if g.fusion and len(ranked) > take:
            g.clipped['mappings'] += len(ranked) - take
        for m in ranked[:take]:
            mappings.append(m)
            d = m['rule']['id']
            loc['rules'][d] = g.docs[d]
    loc['feature_mapping'] = mappings
    loc['unmapped_anchors'] = sorted(set(loc['seed_order']) - {m['anchor'] for m in mappings})
