"""Conservative feature links from the PRD graph, never from the seed or source code."""
from collections import Counter, defaultdict
from dataclasses import dataclass
import math
import re
from typing import Any
from unicodedata import normalize

from .graph import HIERARCHY, tokens
from .prd_semantics import _visible_markdown

KINDS = {'SIMILAR_TO', 'PARALLEL_WITH', 'SHARES_RULE', 'SHARES_ENTITY', 'SYMMETRIC_WITH', 'DEPENDS_ON'}
SYMMETRIC = KINDS - {'DEPENDS_ON'}
LABELS = {'Requirement', 'Rule', 'Behavior', 'Scenario', 'AcceptanceCase', 'Case'}
# These characterize a half of a rule, not a product-specific requirement vocabulary.
_NORMATIVE = re.compile(r'必须|不得|禁止|仅当|至少|至多|不超过|保持|一致|唯一|应当|校验|必填|'
                       r'\b(?:must|required|only if|shall|at least|at most|unique|never|validate)\b', re.I)
_MAPPING = re.compile(r'(?<![\w.])([0-9]{2,}|[A-Z][A-Z0-9_]{2,})\s*[:：=]\s*([^、,，;；|<>\n]{2,80})')
_SPACE = re.compile(r'\s+')
_MAX_NEIGHBORS = 6


def transfer_relation(row):
    return row['type'] in SYMMETRIC or row['extraction_method'] in ('citation_heuristic', 'semantic_inference')


def _normalize(text):
    return _SPACE.sub(' ', normalize('NFKC', text).casefold()).strip(' .。;；')


def _overlap(a, b):
    return len(a & b) / math.sqrt(max(1, len(a) * len(b)))


def _values(text):
    return {_normalize(label): value for value, label in _MAPPING.findall(text)}


@dataclass
class Rule:
    evidence: dict
    norm: str
    fields: dict
    words: set
    values: dict


def _rule(node):
    p = node.get('properties', {})
    path, line = p.get('path'), p.get('start_line')
    raw = p.get('source_row') or p.get('source_text')
    text = p.get('evidence') or p.get('source_text')
    if not (isinstance(path, str) and path and type(line) is int and line > 0
            and isinstance(raw, str) and isinstance(text, str) and text.strip()):
        return None
    if text not in raw:
        # Some exports quote visible Markdown rather than the literal markup.
        if not _visible_markdown(raw, text):
            return None
    fields = {k: v for k in ('action', 'outcome', 'trigger', 'condition', 'applies_to', 'default', 'exception')
              if isinstance(v := p.get(k), str) and v.strip()}
    evidence: dict[str, Any] = dict(document_id=path, line=line, text=text[:560])
    if isinstance(section := p.get('section'), str):
        evidence['section'] = section
    if isinstance(stable_key := p.get('stable_key'), str):
        evidence['stable_key'] = stable_key
    return Rule(evidence, _normalize(text), fields, tokens(text), _values(text))


def _same_citation(a, b):
    return all(a[k] == b[k] for k in ('document_id', 'line', 'text'))


def _catalog(nodes, edges, allow_pending):
    features, evidence = set(), {}
    for node in nodes:
        p = node.get('properties', {})
        if p.get('review_status') in ('denied', 'rejected') or (
                not allow_pending and p.get('review_status') in ('pending', 'unreviewed')):
            continue
        labels = node.get('labels', ())
        i = node.get('node_id', node.get('id'))
        if 'Feature' in labels:
            features.add(i)
        if ('Feature' in labels or LABELS.intersection(labels)) and (rule := _rule(node)):
            evidence[i] = rule
    parents = defaultdict(list)
    for e in edges:
        p = e.get('properties', {})
        if e['type'] not in HIERARCHY or p.get('review_status') in ('rejected', 'denied') or (
                not allow_pending and (p.get('depends_on_unreviewed_edge') or
                                       p.get('review_status') in ('pending', 'unreviewed'))):
            continue
        parents[e['to_id']].append(e['from_id'])
    groups = defaultdict(list)
    for i, rule in evidence.items():
        queue, seen = [i], {i}
        for j in queue:
            if j in features:
                groups[j].append(rule)
                continue  # Do not inherit a child Feature's rules into its parent.
            for parent in parents.get(j, ()):
                if parent not in seen and len(seen) < 48:
                    seen.add(parent)
                    queue.append(parent)
    for i, group in groups.items():
        # The repeated generic requirement/behavior rows common to extracted graphs add no evidence.
        unique = {}
        for row in sorted(group, key=lambda r: (r.evidence['document_id'], r.evidence['line'], r.norm)):
            key = (row.evidence['document_id'], row.evidence['line'], row.norm, tuple(row.fields.items()))
            unique[key] = row
        groups[i] = list(unique.values())
    return groups


def _signals(rules):
    result = set()
    for r in rules:
        if len(r.norm) >= 16 and _NORMATIVE.search(r.norm):
            result.add(('rule', r.norm))
        result.update(('value', v) for v in r.values)
        for field in ('action', 'outcome'):
            result.update((field, w) for w in tokens(r.fields.get(field, '')))
        result.update(('body', w) for w in r.words if not w.isnumeric())
    return result


def _pairs(groups):
    index, per_feature = defaultdict(list), {}
    for i in sorted(groups):
        per_feature[i] = _signals(groups[i])
        for key in per_feature[i]:
            index[key].append(i)
    pairs = set()
    for i, keys in per_feature.items():
        scores = Counter()
        for key in sorted(keys):
            matches = index[key]
            if 1 < len(matches) <= 24:
                for j in matches:
                    if j != i:
                        scores[j] += {'rule': 18, 'value': 10, 'action': 3, 'outcome': 3, 'body': 1}[key[0]]
        pairs.update((min(i, j), max(i, j)) for j, score in
                     sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))[:12] if score >= 5)
    return sorted(pairs)


def _delta(a, b):
    labels = {'trigger': '触发', 'condition': '条件', 'applies_to': '适用范围', 'default': '默认值', 'exception': '例外'}
    result = []
    for k, label in labels.items():
        x, y = a.fields.get(k, ''), b.fields.get(k, '')
        if _normalize(x) != _normalize(y):
            result.append(f'{label}原文抽取值：{x or "未注明"} / {y or "未注明"}')
    return result[:5]


def _evidence(a, b):
    return [dict(a.evidence, side='source'), dict(b.evidence, side='target')]


def _judge(a, b) -> dict[str, Any] | None:
    if _same_citation(a.evidence, b.evidence):
        return None  # A reused citation alone is not independent support for two endpoints.
    delta = _delta(a, b)
    if a.norm == b.norm and len(a.norm) >= 16 and _NORMATIVE.search(a.norm):
        return dict(kind='SHARES_RULE', confidence=.9, reason='两个功能的需求引用了相同的约束文本',
                    shared_rules=[a.evidence['text']], differences=delta,
                    transferable_constraints=[a.evidence['text']] if not delta else [], evidence=_evidence(a, b))
    common = a.values.keys() & b.values.keys()
    if len(common) >= 3 and len(common) / max(len(a.values), len(b.values)) >= .55:
        differences = delta + (['共有项的编号或取值不同，必须使用目标原文的值']
                               if any(a.values[k] != b.values[k] for k in common) else [])
        if a.values.keys() != b.values.keys():
            differences.append('条目集合不同，不复制源功能的集合')
        return dict(kind='PARALLEL_WITH' if differences else 'SIMILAR_TO', confidence=.85,
                    reason='两条需求给出了结构一致且有多个共用条目的键值映射', shared_rules=[],
                    differences=differences,
                    transferable_constraints=['检查目标实现能否覆盖目标 PRD 自身定义的键值条目'],
                    evidence=_evidence(a, b))
    action, outcome = (_overlap(tokens(a.fields.get(k, '')), tokens(b.fields.get(k, '')))
                       for k in ('action', 'outcome'))
    if action >= .5 and outcome >= .5 and _overlap(a.words, b.words) >= .36 and (
            min(len(a.words), len(b.words)) >= 5):
        return dict(kind='SIMILAR_TO', confidence=.7, reason='原子行为的动作和结果均相近，且双方原文支持',
                    shared_rules=[], differences=delta, transferable_constraints=[], evidence=_evidence(a, b))
    return None


def _edge(a, b, props, method):
    props = dict(props)
    kind = props.pop('kind')
    return dict(from_id=a, to_id=b, type=kind, properties=dict(props,
                extraction_method=method, review_status='pending'))


def enrich(raw, *, allow_pending=True):
    groups = _catalog(raw['nodes'], raw['relationships'], allow_pending)
    pairs = _pairs(groups)
    present, degrees = set(), Counter()
    for e in raw['relationships']:
        a, b, kind = e['from_id'], e['to_id'], e['type']
        if a not in groups or b not in groups:
            continue
        if kind == 'SAME_CONCEPT':
            kind = 'SIMILAR_TO'
        if kind in KINDS:
            present.add((min(a, b), max(a, b), kind) if kind in SYMMETRIC else (a, b, kind))
            if e.get('properties', {}).get('extraction_method') in ('citation_heuristic', 'semantic_inference'):
                degrees[a] += 1
                degrees[b] += 1

    def key(e):
        a, b, kind = e['from_id'], e['to_id'], e['type']
        return (min(a, b), max(a, b), kind) if kind in SYMMETRIC else (a, b, kind)

    proposals = []
    for a, b in pairs:
        best = None
        # Use bounded, pair-specific evidence with the most shared terms, not the first PRD lines.
        words_a = set().union(*(r.words for r in groups[a]))
        words_b = set().union(*(r.words for r in groups[b]))
        rows_a = sorted(groups[a], key=lambda r: -len(r.words & words_b))[:12]
        rows_b = sorted(groups[b], key=lambda r: -len(r.words & words_a))[:12]
        for left in rows_a:
            for right in rows_b:
                if (match := _judge(left, right)) and (best is None or match['confidence'] > best['confidence']):
                    best = match
        if best:
            proposals.append(_edge(a, b, best, 'citation_heuristic'))

    selected = []
    for edge in sorted(proposals, key=lambda e: (-e['properties']['confidence'], key(e))):
        a, b, _ = key(edge)
        if key(edge) not in present and max(degrees[a], degrees[b]) < _MAX_NEIGHBORS:
            present.add(key(edge))
            degrees[a] += 1
            degrees[b] += 1
            selected.append(edge)
    return selected


def relation_details(g, i, reverse) -> dict[str, Any]:
    e = g.edges[i]
    p = e['properties']
    confidence = p.get('confidence')
    evidence = p.get('evidence', [])
    if not isinstance(evidence, list):
        evidence = []
    evidence = [dict(row, side={'source': 'target', 'target': 'source'}.get(str(row.get('side')), 'relation'))
                if reverse else row for row in evidence if isinstance(row, dict)]
    if not evidence and isinstance(p.get('path'), str) and isinstance(p.get('evidence'), str):
        evidence = [dict(document_id=p['path'], line=p.get('start_line'), text=p['evidence'], side='relation')]
    return dict(type=e['type'], edge_index=i, reverse=reverse,
                confidence=confidence if type(confidence) in (int, float) and 0 <= confidence <= 1 else None,
                extraction_method=p.get('extraction_method', p.get('origin', 'existing_graph')),
                review_status='pending' if i in g.pending else p.get('review_status', 'unspecified'),
                reason=p.get('reason', ''), shared_rules=p.get('shared_rules', []), differences=p.get('differences', []),
                transferable_constraints=p.get('transferable_constraints', []), evidence=evidence)
