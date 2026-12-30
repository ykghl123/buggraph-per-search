"""Resolve discovery against graph metadata before opening any business files."""
from collections import defaultdict, deque
from pathlib import PurePosixPath

from .graph import CALLABLE, HIERARCHY
from .inputs import rejected


STRATEGIES = ('A1', 'A2', 'A3', 'A4', 'A5')
LIMITS = dict(max_methods=500, max_rules=200, max_findings=20, max_discovery_seeds=3)
FILTERS = ('term', 'feature_id', 'rule_id', 'repo', 'source_path')


def requested(args):
    """Validate discovery options and return the scope or None for bug mode."""
    discover = getattr(args, 'discover', False)
    card = getattr(args, 'issue_card', None)
    if sum(map(bool, (discover, getattr(args, 'bug', None), card))) != 1:
        raise ValueError('请仅选择一个入口：--bug、--issue-card 或 --discover')
    if getattr(args, 'seed_supplement', None) is not None and not card:
        raise ValueError('--seed-supplement 仅适用于 --issue-card')
    filters = {k: getattr(args, k) for k in FILTERS if getattr(args, k, None) is not None}
    if not discover:
        if filters or any(hasattr(args, k) for k in (*LIMITS, 'discover_strategies')):
            raise ValueError('范围与主动发现参数仅适用于 --discover')
        return None
    if not filters:
        raise ValueError('--discover 需要 --term、--feature-id、--rule-id、--repo 或 --source-path 限定范围')
    for key, value in filters.items():
        if key.endswith('_id'):
            if type(value) is not int:
                raise ValueError('节点 ID 必须为整数')
        elif not isinstance(value, str) or not value.strip():
            raise ValueError('分析范围不能为空')
        else:
            filters[key] = value.strip()
    if 'source_path' in filters:
        path = PurePosixPath(filters['source_path'])
        if not path.parts or path.is_absolute() or '..' in path.parts or '\\' in str(path):
            raise ValueError('--source-path 必须是根目录下的相对文件或子目录')
    limits = {k: getattr(args, k, v) for k, v in LIMITS.items()}
    if any(type(v) is not int or v < 1 for v in limits.values()):
        raise ValueError('主动发现预算必须为正整数')
    strategies = {s.strip() for s in getattr(args, 'discover_strategies', ','.join(STRATEGIES)).split(',')}
    if not strategies <= set(STRATEGIES):
        raise ValueError('--discover-strategies 只支持 A1,A2,A3,A4,A5')
    return Scope(filters, limits, strategies)


def _descendants(g, starts):
    """Collect reachable descendants without following pending edges."""
    seen, queue = set(starts), deque(starts)
    while queue:
        for j, kind, k in g.out[queue.popleft()]:
            if kind in HIERARCHY | {'CONTAINS_REQUIREMENT', 'CONTAINS_CASE'} and j not in seen and k not in g.pending:
                seen.add(j)
                queue.append(j)
    return seen


class Scope:
    """Track discovery filters, budgets, strategies and clipping statistics."""

    def __init__(self, filters, limits, strategies):
        self.filters, self.limits, self.strategies = filters, limits, strategies
        self.stats = dict(scope=filters, limits=limits, strategies=sorted(strategies), clipped={})

    def restrict(self, g):
        """Select graph methods and rules within the requested discovery scope."""
        f = self.filters
        features = {i for i in g.doc_ids if 'Feature' in g.nodes[i]['labels'] and not rejected(g.nodes[i]['properties'])}
        docs = set(g.docs)
        if 'feature_id' in f:
            if f['feature_id'] not in features:
                raise ValueError('--feature-id 未匹配融合图功能节点')
            docs &= _descendants(g, [f['feature_id']])
        if 'rule_id' in f:
            docs &= {f['rule_id']}
        term = f.get('term', '').casefold()

        def matches(i):
            """Check a node against the discovery search term."""
            props = g.nodes[i]['properties']
            return any(term in str(props.get(k, '')).casefold() for k in ('name', 'source_text', 'title', 'evidence'))

        terms = _descendants(g, [i for i in features if matches(i)]) if term else set()
        matching = {d for d in docs if not term or d in terms or matches(d)}
        methods, included, linked, tests = {}, set(), set(), set()
        self.covered = set()
        for i, node in g.nodes.items():
            p = node['properties']
            if not CALLABLE.intersection(node['labels']) or rejected(p):
                continue
            citations = g.citations.get(i, ())
            links = {e['from_id'] for _, e in citations if e['type'] == 'IMPLEMENTED_BY'}
            if 'repo' in f and p.get('source_project') != f['repo']:
                continue
            path = PurePosixPath(p.get('path', ''))
            if path.is_absolute() or '..' in path.parts or ('source_path' in f and not path.is_relative_to(f['source_path'])):
                continue
            coverage = {e['from_id'] for k, e in citations if e['type'] == 'EXERCISES' and k not in g.pending}
            self.covered.update(coverage)
            if citations and not links:
                tests.update(matching & {e['from_id'] for _, e in citations})
                continue
            linked.update(links)
            eligible = links & (docs if term and matches(i) else matching)
            if not eligible and ('rule_id' in f or 'feature_id' in f or (term and not matches(i))):
                continue
            methods[i] = eligible
            included.update(eligible)
        missing = (tests if 'repo' in f or 'source_path' in f else matching) - linked
        if not methods and not missing:
            raise ValueError('分析范围交集未匹配方法或条款；未扩大范围')
        ordered = sorted(included) + sorted(missing)
        selected = set(ordered[:self.limits['max_rules']])
        ids = sorted((i for i, rules in methods.items() if not rules or rules & selected),
                     key=lambda i: (not bool(methods[i]), i))
        allowed = set(ids[:self.limits['max_methods']])
        self.missing = sorted(missing & selected)
        self.stats.update(methods=len(allowed), rules=len(selected), method_ids=sorted(allowed), rule_ids=sorted(selected))
        self.stats['clipped'].update(methods=len(methods)-len(allowed), rules=len(ordered)-len(selected))

        # Keep original edge offsets for evidence, but never traverse an excluded method or rule.
        excluded = (set(g.docs) - selected) | {i for i, n in g.nodes.items() if CALLABLE.intersection(n['labels']) and i not in allowed}
        for index in (g.out, g.inc, g.pending_links, g.links):
            for i in list(index):
                if i in excluded:
                    del index[i]
                else:
                    index[i] = [entry for entry in index[i] if entry[0] not in excluded]
        g.owner = {i: owner for i, owner in g.owner.items() if i not in excluded and owner not in excluded}
        for k, edge in list(g.edges.items()):
            if edge['from_id'] in excluded or edge['to_id'] in excluded:
                del g.edges[k]
                g.pending.discard(k)
        g.docs = {d: text for d, text in g.docs.items() if d in selected}
        g.citations = defaultdict(list, {i: [(k, e) for k, e in g.citations[i] if e['from_id'] in selected] for i in allowed})
        g.cross = defaultdict(list, {d: [x for x in g.cross[d] if x[0] in allowed] for d in selected})
        g.rules = defaultdict(set, {i: g.rules[i] & selected for i in allowed})
        return allowed
