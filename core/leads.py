"""Keep impact coverage independent of the shortlist and its per-feature limits."""
from collections import defaultdict, deque
from dataclasses import dataclass, replace
from pathlib import PurePosixPath

from .analysis import tokens
from .inputs import CROSS, SEMANTIC
from .expansion import A, B, C, D, E
from .candidate_ranking import FUNCTION
from .models import UNKNOWN, Evidence, EvidenceType, ReportGroup
from .recall import recalled


@dataclass(frozen=True)
class Route:
    nodes: tuple
    kinds: tuple = ()
    pending: bool = False

    def step(self, link):
        i, kind, hint = link
        return Route(self.nodes + (i,), self.kinds + (kind,), self.pending or hint)


def walk(g, root, kinds, depth):
    queue = deque([root])
    seen = set(root.nodes)
    while queue:
        route = queue.popleft()
        yield route
        if len(route.kinds) - len(root.kinds) >= depth:
            continue
        for link in g.links.get(route.nodes[-1], ()):
            i, kind, _ = link
            if kind in kinds and i not in seen:
                seen.add(i)
                queue.append(route.step(link))


def routes(g, anchor, project):
    root = Route((anchor,))
    for kind, label in [('<CALLS', '上游调用'), ('CALLS', '下游依赖')]:
        for r in walk(g, root, {kind}, project.call_depth):
            if r.kinds:
                yield '待审调用' if r.pending else label, r
    semantic = SEMANTIC | {'<' + k for k in SEMANTIC}
    for link in g.links.get(anchor, ()):
        i, kind, _ = link
        first = root.step(link)
        if kind in {'<IMPLEMENTED_BY', '<EXERCISES'}:
            for r in walk(g, first, semantic, project.feature_depth):
                for target in g.links.get(r.nodes[-1], ()):
                    if target[1] in CROSS:
                        label = '同一契约' if len(r.kinds) == 1 else '关联需求'
                        yield '用例覆盖' if 'EXERCISES' in (target[1], kind[1:]) else label, r.step(target)
        elif kind.lstrip('<') in {'SHARES_FIELD', 'OVERRIDES'}:
            yield '共享字段' if 'FIELD' in kind else '覆写方法', first
        elif kind in {'<DEFINES_METHOD', '<DEFINES_FUNCTION', 'CALLS'}:
            for target in g.links[i]:
                if kind == 'CALLS' and target[1] == '<CALLS':
                    yield '共用依赖', first.step(target)
                elif kind.startswith('<') and target[1] == kind[1:]:
                    yield '同属实现', first.step(target)
    yield from similarities(g, anchor)


def similarities(g, anchor):
    root = Route((anchor,))
    words = tokens(g.methods[anchor]['name'])
    fingerprint = g.nodes[anchor]['properties'].get('ast_fingerprint')
    for j, other in g.methods.items():
        if fingerprint and fingerprint == g.nodes[j]['properties'].get('ast_fingerprint'):
            yield '结构指纹相同', root.step((j, 'AST_FINGERPRINT', False))
        elif len(words) >= 2:
            target = tokens(other['name'])
            if len(words & target) >= 2 and len(words & target) * 2 >= len(words | target):
                yield '名称相似', root.step((j, 'NAME_SIMILARITY', False))


def from_path(g, p):
    kinds = tuple(('~' + s['inferred']['kind'] if 'inferred' in s else
                   ('<' if s['reverse'] else '') + s['type']) for s in p['steps'])
    pending = p['unreviewed'] or any(g.nodes[n]['properties'].get('review_status') in
                                     ('pending', 'unreviewed') for n in p['nodes'])
    return Route(tuple(p['nodes']), kinds, pending)


def test_target(g, i, reasons):
    path = PurePosixPath(g.methods[i]['path'])
    if {'test', 'tests', '__tests__'} & set(path.parts) or path.stem.startswith('test_'):
        return True
    if path.name.endswith(('Test.java', '.test.ts', '.spec.ts', '_test.py')):
        return True
    return any(r.kinds and r.kinds[-1] == 'EXERCISES' for r in reasons.values()) and not any(
        kind == '<IMPLEMENTED_BY' for _, kind, _ in g.links[i])


def _route_evidence(i, reason, route):
    kind = EvidenceType.CALL_CHAIN if reason in {'待审调用', '上游调用', '下游依赖'} else EvidenceType.GRAPH
    inferred = any(k.startswith('~') or k in {'AST_FINGERPRINT', 'NAME_SIMILARITY'} for k in route.kinds)
    return Evidence(kind, source=reason, associated_node=i, pending_review=bool(route.pending),
                    inferred=inferred, graph_path=dict(nodes=list(route.nodes), kinds=list(route.kinds)))


def group(g, anchors, ranked, project, *, seed_id=UNKNOWN):
    hits = defaultdict(dict)
    for anchor in anchors:
        for reason, route in routes(g, anchor, project):
            i = route.nodes[-1]
            if i not in g.methods or i in anchors:
                continue
            prev = hits[i].get(reason)
            if not prev or (route.pending, len(route.kinds)) < (prev.pending, len(prev.kinds)):
                hits[i][reason] = route
    labels = {A: '调用通道', B: '源码特征' if g.source_root else '名称特征', C: '同级结构',
              D: '实体数据流', E: '规则横向', FUNCTION: '业务功能'}
    selected = {r.code_node_id: r for r in ranked['candidates']}
    for i, row in selected.items():
        for channel, paths in row.graph_paths.items():
            if paths:
                hits[i][labels[channel]] = from_path(g, paths[0])
    result = {group.value: [] for group in ReportGroup}
    for i, reasons in hits.items():
        keys = reasons.keys()
        if test_target(g, i, reasons):
            key = '弱关联线索'
            reasons['测试覆盖'] = next(iter(reasons.values()))
        elif keys & {'上游调用', '下游依赖'}:
            key = '调用链回归'
        elif (keys & {'业务功能', '同一契约', '关联需求', '共享字段', '覆写方法', '结构指纹相同', '规则横向'}
              or ('名称相似' in keys and keys & {'同属实现', '共用依赖', '实体数据流', '源码特征'})
              or ('源码特征' in keys and '实体数据流' in keys)):
            key = '同类缺陷候选'
        else:
            key = '弱关联线索'
        row = selected[i] if i in selected else recalled(g, seed_id, {'code_node_id': i})
        # Keep supplemental routes separate from scored graph paths and their display priority.
        extra = [_route_evidence(i, reason, route) for reason, route in reasons.items()
                 if reason not in labels.values() and reason != '测试覆盖']
        row = replace(row, report_group=ReportGroup(key), call_chain_regression=bool(keys & {'上游调用', '下游依赖'}),
                      recall_channels=[*row.recall_channels, *(e.source for e in extra)],
                      evidence=(*row.evidence, *extra))
        result[key].append((i, reasons, row))
        if i in selected:
            selected[i] = row
    ranked['candidates'] = list(selected.values())
    for rows in result.values():
        rows.sort(key=lambda x: (x[2].score is UNKNOWN, x[2].score_components is UNKNOWN,
                                 not ('名称相似' in x[1] and '同属实现' in x[1]),
                                 -x[2].score if x[2].score is not UNKNOWN else 0,
                                 min(len(r.kinds) for r in x[1].values()), x[0]))
    return result


def fusion_groups(g, ranked):
    result = {group.value: [] for group in ReportGroup}
    selected = {r.get('cross_id', r.candidate_id) for r in ranked['candidates']}
    updated = {}
    traces = 0
    for row in ranked['pool']:
        info = row.fusion
        chosen = row.get('cross_id', row.candidate_id) in selected
        reasons = {}
        for channel, paths in row.graph_paths.items():
            for path in paths:
                route = from_path(g, path)
                label = channel
                if all(k in ('CALLS', '<CALLS') for k in route.kinds) and len(set(route.kinds)) == 1:
                    label = '待审调用' if route.pending or path['inferred'] else (
                        '上游调用' if route.kinds[0].startswith('<') else '下游依赖')
                reasons.setdefault(label, route)
        if not chosen and not (row.call_chain_regression or info['test'] or '待审调用' in reasons or info.get('gap')):
            # Keep a small sample of unsupported hits outside the main ranking.
            if row.score_components['families'] or traces >= 3:
                continue
            traces += 1
        if info['test']:
            key = ReportGroup.WEAK_LEAD
            reasons['测试覆盖'] = next(iter(reasons.values()), Route((row.code_node_id,)))
        elif chosen and (info['independent'] or 'implementation' in row.get('score_components', {}).get('families', ())):
            key = ReportGroup.SAME_CLASS
        elif row.call_chain_regression:
            key = ReportGroup.CALL_CHAIN_REGRESSION
        else:
            key = ReportGroup.WEAK_LEAD
        if row.cross_id is not UNKNOWN and row.report_group is not UNKNOWN:
            key = row.report_group  # later provenance must not promote an already processed target
        row = replace(row, report_group=key)
        result[key.value].append((row.code_node_id, reasons, row))
        updated[row.get('cross_id', row.candidate_id)] = row
    ranked['candidates'] = [updated[r.get('cross_id', r.candidate_id)] for r in ranked['candidates']]
    return result
