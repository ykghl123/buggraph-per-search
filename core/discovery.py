"""Bounded business checks over the scope-restricted graph; never execute source."""
from collections import Counter, defaultdict
from dataclasses import replace
import re

from . import dedup, fusion
from .dimension_recall import IMPLEMENTATION, describe
from .graph import DEFINES
from .leads import test_target
from .models import UNKNOWN, Classification, Evidence, EvidenceType, ReportGroup
from .recall import recalled
from .verification import CASES, verify_groups


def logic(source, method):
    # Restrict self-comparisons to simple, stable operands. Floating NaN checks are legal.
    header = ' '.join(method['lines'].values()).split('{', 1)[0]
    floating = set(re.findall(r'\b(?:double|float|Double|Float)\s+(\w+)', header + ' ' + source.body))
    safe = set(source.params) - floating
    for fact in source.facts:
        expr = fact['expression']
        if fact['kind'] == 'write' and fact['operator'] == '=' and expr == fact['target'] and expr in safe:
            yield '参数自赋值，核实应写入的目标字段', fact['line']
        if fact['kind'] not in ('if', 'return', 'ternary'):
            continue
        check = expr.split('?', 1)[0].removeprefix('return ').strip()
        if fact['kind'] == 'if' and check in ('true', 'false'):
            yield '恒定分支，核对开关与可达性', fact['line']
        if fact['kind'] == 'ternary' and len(set(fact['branches'])) == 1 and '@' not in expr:
            yield '条件两侧返回同一表达式', fact['line']
        parts = re.split(r'\s*(&&|\|\|)\s*', check)
        if len(parts) > 1 and len(set(parts[1::2])) > 1:
            continue
        seen = {}
        for segment in parts[::2]:
            if m := re.fullmatch(r'(\w+)(?:\s*(?:==|!=|<=|>=|<|>)\s*\1|\.equals\(\s*\1\s*\))', segment):
                if m[1] in safe:
                    yield '业务参数自比较', fact['line']
            match = re.fullmatch(r'(!?)(\w+)(?:\s*(==|!=)\s*(\w+(?:\.\w+)?))?', segment)
            if not match or match[2] not in safe:
                continue
            neg, name, op, value = match.groups()
            op, value = op or ('!=' if neg else '=='), value or 'true'
            if name in seen:
                prev, literal = seen[name]
                conjunction = parts[1] == '&&'
                if value == literal:
                    yield '重复业务判断' if prev == op else '相反业务条件，结果恒定', fact['line']
                elif prev == op == ('==' if conjunction else '!=') and all(
                        re.fullmatch(r'(?:\w+\.)?[A-Z_]+|true|false|\d+', v) for v in (literal, value)):
                    yield '互斥常量导致分支恒定，需核对枚举别名', fact['line']
            seen[name] = op, value


def flow(source):
    writes = {}
    outputs = {r['expression'] for r in source.of('return')}
    for fact in source.of('write'):
        name, expr = fact['target'], fact['expression']
        if name in writes and writes[name] != expr and (name in outputs or '.' in name or name in source.params):
            yield '重复写入可能覆盖默认值、状态或最终输出：' + name, fact['line']
        if '.' in name and (expr in ('null', 'false', '0') or
                            ('.' in expr and re.fullmatch(r'\w+\.\w+', expr) and
                             name.split('.')[-1] != expr.split('.')[-1] and not expr.split('.')[-1].isupper())):
            yield '对象转换字段清空或异名映射：' + name, fact['line']
        if name.lower().endswith(('state', 'status')) and not source.of('if') and not source.of('switch'):
            yield '状态写入未见本地前态检查，核对上游前置条件', fact['line']
        writes[name] = expr
    for fact in source.of('collection'):
        if fact['target'].split('.')[-1] in ('filter', 'map', 'flatMap', 'distinct'):
            if fact['expression'] in ('x -> false', 'x -> null') or re.fullmatch(r'\w+\s*->\s*(?:false|null)', fact['expression']):
                yield '集合转换恒为空或全部过滤', fact['line']
            elif re.search(r'(?:^|[;{}])\s*\w+(?:\.stream\(\))?\.(?:filter|map|flatMap|distinct)\([^;]*\);', source.body):
                yield '集合转换结果未接收，核对最终输出', fact['line']
    for ret in source.of('return'):
        if ret['expression'] in ('false', 'true', 'null') and source.params and source.of('write'):
            yield '写入后返回常量，核对输入与最终输出契约', ret['line']


def _families(g, i, contexts):
    for ctx in contexts:
        rule = ctx['rule']
        if rule['direct']:
            yield ('feature', ctx['feature']['id'])
            yield ('rule', rule['text'])
    for target, _ in g.neighbors(i, IMPLEMENTATION):
        yield ('interface', target)
    for owner, _ in g.neighbors(i, DEFINES, 'in'):
        for target, _ in g.neighbors(owner, IMPLEMENTATION | {'INHERITS'}):
            yield ('interface', target, g.methods[i]['signature'].split('.')[-1])


def _parallel(g, rows):
    # Compare against one representative and one differing implementation per group.
    groups = defaultdict(dict)
    for row in rows:
        for finding in row.static_record.static_analysis['findings']:
            rule = finding['rule']
            if finding['level'] != 'E2' or finding['gap'] or not rule or 'actual' not in finding:
                continue
            contexts = (c for c in row.business_context if c['rule']['id'] == finding['doc'])
            condition = dedup.canonical(['trigger_condition' in row, row.get('trigger_condition')])
            for key in _families(g, row.code_node_id, contexts):
                case = finding.get('case', {})
                precondition = dedup.canonical(['precondition' in case, case.get('precondition')])
                group = groups[key, dedup.canonical(rule), condition, precondition]
                group[row.cross_id] = (row.code_node_id, finding['actual'], finding['conclusion'])
    peers = defaultdict(set)
    for group in groups.values():
        base = next(iter(group.values()))
        other = next((v for v in group.values() if v[1] != base[1]), None)
        if not other:
            continue
        for key, (i, actual, conclusion) in group.items():
            peer = base if actual != base[1] else other
            if i != peer[0] and conclusion != 'CONSISTENT':
                peers[key].add(peer[0])
    return peers


def _rows(g, scope, analyze, snapshot):
    pool = fusion.Pool(g, dict(anchors=[], seed_id='discover'))
    for i in sorted(g.methods):
        if test_target(g, i, {}) or (g.citations[i] and all(e['type'] == 'EXERCISES' for _, e in g.citations[i])):
            continue
        source = analyze(i)
        notes = []
        if not source.gap:
            for channel, checks in [('A1', logic(source, g.methods[i])), ('A4', flow(source))]:
                if channel in scope.strategies:
                    notes.extend(dict(strategy=channel, reason=reason, line=line) for reason, line in dict.fromkeys(checks))
        conditions = {dedup.canonical(p['trigger_condition']): p['trigger_condition'] for _, e in g.citations[i]
                      if 'trigger_condition' in (p := e.get('properties', {}))}
        g.clipped['conditions'] += max(0, len(conditions) - fusion.MAX_PATHS)
        for condition in [conditions[k] for k in sorted(conditions)[:fusion.MAX_PATHS]] or [UNKNOWN]:
            contexts = pool._rules(i, condition)
            if not notes and not contexts:
                continue
            docs = {c['rule']['id'] for c in contexts}
            paths = [describe(g, g.path([e['from_id'], i], [k])) for k, e in g.citations[i]
                     if e['from_id'] in docs and ('trigger_condition' not in e.get('properties', {}) or
                        dedup.canonical(e['properties']['trigger_condition']) == dedup.canonical(condition))]
            features = sorted({c['feature']['id'] for c in contexts if c['rule']['direct']})
            row = recalled(g, 'discover', dict(code_node_id=i, trigger_condition=condition, business_context=contexts,
                graph_paths={'PRD': paths} if paths else {}, candidate_type='DISCOVERY', call_chain_regression=False,
                discovery=dict(notes=notes), fusion=dict(snapshot=g.nodes[i]['properties'].get('snapshot'),
                independent=bool(features), features=features, test=False, same_feature=False, observations=[],
                calls=[], cross_from=[], exploratory=False)))
            evidence = tuple(Evidence(EvidenceType.SOURCE, source=n['strategy'], associated_node=i, inferred=True,
                                      file_path=row.file_path, start_line=n['line'], content=n['reason']) for n in notes)
            yield replace(row, cross_id=dedup.identity(row, snapshot), parent_ids=['discover'], parent_id='discover', round=0,
                          evidence=row.evidence + evidence, report_group=ReportGroup.SAME_CLASS)


def _grade(g, row, scope, peers):
    strategies = scope.strategies
    notes = row.discovery['notes']
    channels = {n['strategy'] for n in notes}
    data = row.static_record.static_analysis if row.static_record else dict(findings=[], gaps=['未启用静态验证'])
    deviations = dedup.deviations(row)
    cases = []
    for f in data['findings']:
        d = f['doc']
        if f['conclusion'] != 'CONSISTENT':
            channels.add('A2')
            if f['rule'] and f['rule']['kind'] in ('state', 'return', 'default', 'field'):
                channels.add('A4')
        if 'A5' in strategies and 'case' in f:
            case = dict(f['case'], covered=d in scope.covered)
            cases.append(case)
            if not case['covered'] or case['result'] in ('静态偏差', '证据不足'):
                channels.add('A5')
    if peers:
        channels.add('A3')
    if not row.static_record and row.business_rules:
        channels.add('A2')
    channels &= strategies
    if not channels:
        return None
    applicable = [f for f in deviations if 'A2' in channels or peers or
                  ('A4' in channels and f['rule']['kind'] in ('state', 'return', 'default', 'field')) or
                  any(c['doc'] == f['doc'] and c['result'] == '静态偏差' for c in cases)]
    conflict = any(c['result'] == '证据不足' for c in cases)
    possible = any(f['conclusion'] == 'POSSIBLE_INCONSISTENCY' for f in data['findings'])
    if row.classification == Classification.CONTROL:
        grade = 'CONTROL'
    elif applicable and not data['gaps'] and not conflict:
        grade = 'A'
    elif peers or applicable or (possible and channels & {'A2', 'A4'}):
        grade = 'B'
    elif notes:
        grade = 'C'
    else:
        grade = 'D'
    info = dict(row.discovery, strategies=sorted(channels), grade=grade, peers=sorted(peers), cases=cases,
                gaps=data['gaps'], constraints=[f['expected'] for f in data['findings']],
                static_behavior=[{k: f[k] for k in ('doc', 'actual', 'difference', 'trigger', 'control') if k in f}
                                 for f in data['findings']])
    return replace(row, discovery=info, recall_channels=[*row.recall_channels, *sorted(channels)],
                   report_group=ReportGroup.SAME_CLASS if grade in ('A', 'B') else ReportGroup.WEAK_LEAD)


def find(g, scope, analyze, versions, snapshot, total):
    rows = list(_rows(g, scope, analyze, snapshot))
    if versions is not None:
        groups = {'targets': [(r.code_node_id, {}, r) for r in rows]}
        contexts = {r.cross_id: dict(target=r.cross_id, snapshot=snapshot, anchors=[], rules=[], parents=['discover'],
                                     scope=scope.filters) for r in rows}
        verify_groups(g, [], dict(candidates=[]), groups, versions, analyze=analyze, contexts=contexts)
        rows = [r for _, _, r in groups['targets']]
    peers = _parallel(g, rows) if versions is not None and 'A3' in scope.strategies else {}
    found = [result for r in rows if (result := _grade(g, r, scope, peers.get(r.cross_id, ())))]
    found.sort(key=lambda r: (('A','B','C','D','CONTROL').index(r.discovery['grade']), r.code_node_id, r.cross_id))
    gaps = [dict(doc=d, grade='D', reason='范围内缺少业务实现映射') for d in scope.missing
            if 'A2' in scope.strategies or ('A5' in scope.strategies and CASES.intersection(g.nodes[d]['labels']))]
    cap = min(total, scope.limits['max_findings'])
    kept = found[:cap]
    visible = gaps[:cap-len(kept)]
    clipped = len(found) + len(gaps) - len(kept) - len(visible)
    counts = Counter(r.discovery['grade'] for r in kept)
    counts['D'] += len(visible)
    scope.stats['clipped']['findings'] = clipped
    scope.stats.update(checked=len(rows) if versions else 0, grades=dict(counts), gaps=visible,
                       findings=len(kept) + len(visible), stop='finding_budget' if clipped else
                       'scope_budget' if any(scope.stats['clipped'].values()) else 'scope_complete')
    return kept
