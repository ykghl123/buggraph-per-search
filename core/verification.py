"""Check each direct citation atomically, then annotate the already grouped candidates."""
from collections import defaultdict
from functools import cache
from itertools import islice
from pathlib import PurePosixPath
import json
import re

from . import counterevidence, dedup, evidence_policy, probe, rule_validation, source_analysis
from .counterevidence import CounterStatus
from .models import UNKNOWN, Evidence, EvidenceLevel, EvidenceType, VerificationRecord, VerificationStatus
from .rule_validation import Conclusion


CASES = {'AcceptanceCase', 'Scenario', 'Case'}


def _location(g, source, files):
    """Resolve a source location against the graph's file nodes."""
    if source.gap:
        return source.gap
    props = g.nodes[source.node]['properties']
    path = PurePosixPath(source.path)
    resolved = g.source_paths[source.path]
    repo = props.get('source_project')
    if ('..' in path.parts or path != resolved or (repo is not None and path.parts[0] != repo)
            or any(p.get('source_project', repo) != repo for p in files)):
        return '源码路径或仓库归属不一致'
    return evidence_policy.source_digest_gap(g.source_digests[g.source_root / resolved], props, files)


def _citation(g, source, edge, versions, files):
    """Check a citation against the source and version information."""
    doc, i = edge['from_id'], source.node
    node = g.nodes[doc]
    p, target, link = node['properties'], g.nodes[i]['properties'], edge.get('properties', {})
    text = p.get('source_text')
    if doc not in g.doc_ids or not evidence_policy.CLAUSES.intersection(node['labels']) or not (
            isinstance(text, str) and text.strip() and isinstance(p.get('path'), str) and p['path'].strip()):
        return '缺少真实 PRD 条款原文或路径'
    if edge['to_id'] != i:
        return '测试覆盖或间接关系不能证明业务实现'
    gap = evidence_policy.direct_citation_gap(edge['type'], link, doc, i, p, target)
    if gap:
        return gap
    ev = link['evidence']
    if not evidence_policy.snapshot_matches(versions, p, target, link, ev, files):
        return '图谱或引文快照缺失或冲突'
    if source.gap:
        return source.gap
    method = g.methods[i]
    n = ev.get('line')
    if (type(n) is not int or n not in method['evidence_lines'] or ev.get('path') != source.path
            or not isinstance(ev.get('code'), str) or ev['code'].strip() != method['lines'][n]
            or ev.get('signature', method['signature']) != method['signature']):
        return '目标方法、源码引用行、路径或片段不匹配'
    return ''


def _pair(g, source, doc, index, link, snapshot):
    """Check the source and document pairing for a graph link."""
    p = g.nodes[doc]['properties']
    ev = link['evidence']
    line = ev['line']
    common = dict(checked=True, snapshot=snapshot, source=link['match_strategy'],
                  graph_path=g.path([doc, source.node], [index]))
    return (Evidence(EvidenceType.PRD, associated_node=doc, file_path=p['path'],
                     start_line=ev.get('prd_line', p['start_line']), content=p['source_text'], **common),
            Evidence(EvidenceType.SOURCE, associated_node=source.node, file_path=source.path,
                     start_line=line, content=g.methods[source.node]['lines'][line], **common))


def _acceptance(finding, props, link):
    """Evaluate acceptance evidence for a finding and its link."""
    case = dict(doc=finding['doc'], result='证据不足',
                **{k: props[k] for k in ('precondition', 'input', 'expected') if k in props})
    if finding['gap'] or finding['conclusion'] not in (Conclusion.CONSISTENT, Conclusion.INCONSISTENT):
        return case
    if 'precondition' in case or 'precondition' in link:
        if ('precondition' not in case or 'precondition' not in link or
                dedup.canonical(case['precondition']) != dedup.canonical(link['precondition'])):
            return case
    if 'input' in case or 'expected' in case:
        if 'input' not in case or 'expected' not in case:
            return case
        try:
            test, expected, control = probe.examples(finding)
        except ValueError:
            return case
        pair = dedup.canonical([case['input'], case['expected']])
        if pair == dedup.canonical([control['input'], control['expected']]):
            case['result'] = '对照输入，未命中偏差条件'
            return case
        if pair != dedup.canonical([test, expected]):
            return case
    case['result'] = '静态偏差' if finding['conclusion'] == Conclusion.INCONSISTENT else '静态一致'
    return case


def _conflicts(findings):
    """Identify conflicting findings."""
    grouped = defaultdict(list)
    for finding in findings:
        rule = finding['rule']
        if not finding['gap'] and rule and rule['value'] is not None:
            grouped[rule['kind'], rule['field'], rule['minimum']].append(finding)
    for (kind, _, _), group in grouped.items():
        values = {f['rule']['value'] for f in group}
        if kind == 'default':
            values = {value in ('true', '开启') for value in values}
        if len(values) > 1:
            yield from group


def _callers(g, i, versions, files, analyze):
    """Examine caller evidence for a candidate method."""
    target = g.nodes[i]['properties']
    links = ((j, k) for j, k in g.neighbors(i, {'CALLS'}, 'in') if j in g.methods)
    for j, k in islice(links, 20):
        caller = analyze(j)
        props = g.nodes[j]['properties']
        edge = g.edges[k]['properties']
        context = files[caller.path]
        if (_location(g, caller, context) or evidence_policy.untrusted(props) or evidence_policy.untrusted(edge)
                or not evidence_policy.versioned(versions, 'code', props, *context)
                or not evidence_policy.same_snapshot(versions, target, props, edge, *files[target['path']], *context)):
            yield None
        else:
            yield caller


def _verify(g, row, versions, files, analyze, seeds, *, context=None):
    """Verify a candidate against its seed and supporting evidence."""
    i = row.code_node_id
    source = analyze(i)
    target_files = files[source.path]
    location = _location(g, source, target_files)
    gaps = [location] if location else []
    if not g.citations[i]:
        gaps.append('缺少目标 PRD → 方法直边')
    callers = list(_callers(g, i, versions, files, analyze)) if not location else []
    differences = [d for seed in seeds for d in source_analysis.compare(seed, source)]
    seed_rules = {g.docs[d] for seed in seeds for d in g.rules[seed.node] if isinstance(g.docs[d], str)}
    if context is not None:
        seed_rules = {g.docs[d] for d in context['rules']}
    evidence, counters, findings = [], [], []
    snapshot = versions['merged_sha256']
    for index, edge in g.citations[i]:
        doc = edge['from_id']
        p, link = g.nodes[doc]['properties'], edge.get('properties', {})
        if row.trigger_condition is not UNKNOWN and 'trigger_condition' in link and (
                json.dumps(link['trigger_condition'], sort_keys=True) != json.dumps(row.trigger_condition, sort_keys=True)):
            continue
        text = p.get('source_text')
        text = text if isinstance(text, str) else ''
        rule = rule_validation.parse(text)
        gap = _citation(g, source, edge, versions, target_files) or location
        excluded = bool(re.fullmatch(r'本条款不适用于方法\s*' + re.escape(source.name) + r'。?', text))
        line = link['evidence']['line'] if not gap else None
        if not gap and not excluded and not (rule and rule_validation.relevant(rule, source, line)):
            gap = '条款与引用行的适用关系未证实' if rule else '未建模条款，需人工核对'
        if gap:
            gaps.append(f'融合 #{doc}：{gap}')
            result = dict(conclusion=Conclusion.INSUFFICIENT, difference=gap)
        elif excluded:
            result = dict(conclusion=Conclusion.NOT_APPLICABLE, difference='目标方法被条款明确排除')
        else:
            result = rule_validation.validate(rule, source)
            if result['conclusion'] == Conclusion.INSUFFICIENT:
                gaps.append(result['difference'])
        checks = counterevidence.inspect(source, rule, result, text, callers, bool(seed_rules and text not in seed_rules),
                                         grounded=not gap)
        if result['conclusion'] == Conclusion.INCONSISTENT and any(
                c['status'] == CounterStatus.POSSIBLE and c['direction'] != '平行实现' for c in checks):
            result['conclusion'] = Conclusion.POSSIBLE
        for check in checks:
            if check['status'] not in (CounterStatus.CONFIRMED, CounterStatus.POSSIBLE):
                continue
            lines = check['lines']
            node = check['node'] if lines else doc
            prop = g.nodes[node]['properties']
            counters.append(Evidence(EvidenceType.COUNTER, source=check['direction'], associated_node=node,
                                     file_path=prop.get('path'), start_line=lines[0] if lines else prop.get('start_line'),
                                     content=check['reason'], inferred=check['status'] == CounterStatus.POSSIBLE,
                                     checked=check['status'] == CounterStatus.CONFIRMED, snapshot=snapshot,
                                     graph_path={'edge_index': index, 'lines': lines}))
        findings.append(dict(result, doc=doc, edge=index, scope=link.get('scope') or f'目标方法 #{i}', expected=text,
                             rule=rule, prd_path=p.get('path'), prd_line=p.get('start_line') if gap else
                             link['evidence'].get('prd_line', p['start_line']),
                             method=i, path=source.path, line=line, checks=checks, gap=gap,
                             level=row.evidence_level.value))
    if not findings and not gaps:
        gaps.append('缺少当前触发条件的目标 PRD 直边')
    for finding in _conflicts(findings):
        reason = '同一目标存在冲突条款，请核对适用版本和范围'
        gaps.append(reason)
        finding.update(conclusion=Conclusion.INSUFFICIENT, difference=reason, gap=reason)
    for finding in findings:
        doc = finding['doc']
        if CASES.intersection(g.nodes[doc]['labels']):
            link = g.edges[finding['edge']].get('properties', {})
            case = finding['case'] = _acceptance(finding, g.nodes[doc]['properties'], link)
            if (not finding['gap'] and finding['conclusion'] in (Conclusion.CONSISTENT, Conclusion.INCONSISTENT)
                    and case['result'] not in ('静态偏差', '静态一致')):
                reason = '验收前提、输入或预期未匹配：' + case['result']
                finding.update(conclusion=Conclusion.INSUFFICIENT, gap=reason, difference=reason)
                gaps.append(f'融合 #{doc}：{reason}')
        if not finding['gap'] and finding['conclusion'] != Conclusion.NOT_APPLICABLE:
            index = finding['edge']
            evidence.extend(_pair(g, source, finding['doc'], index, g.edges[index]['properties'], snapshot))
            finding['level'] = EvidenceLevel.E2.value
    # A local counterexample cannot dispose of other open contracts on the same method.
    if findings and not gaps and all(any(c['status'] == CounterStatus.CONFIRMED for c in f['checks'])
                                    for f in findings):
        status = VerificationStatus.REJECTED
    elif not any(f['conclusion'] not in (Conclusion.INSUFFICIENT, Conclusion.NOT_APPLICABLE) for f in findings):
        status = VerificationStatus.BLOCKED
    else:
        status = VerificationStatus.STATIC_CHECKED
    details = dict(findings=findings, gaps=list(dict.fromkeys(gaps)), facts=list(source.facts),
                   differences=differences, snapshot=snapshot, file_verified=not location)
    if context is not None:
        details['context'] = context
    number = row.round if context is not None else len(row.verification_history)+1
    record = VerificationRecord(round=number, verification_type='static',
                                conclusion=status, evidence=tuple(evidence), counter_evidence=tuple(counters),
                                static_analysis=details, blocked_reason='；'.join(details['gaps']) or None)
    return row.with_verification(record)


def verify_groups(g, anchors, ranked, groups, versions, *, analyze=None, contexts=None):
    """Verify grouped candidates and update both groups and rankings in place.

    Args:
        g: Graph containing methods and source files.
        anchors: Default seed method IDs.
        ranked: Ranking whose candidate list receives the verified rows.
        groups: Candidate rows grouped with their indices and reasons.
        versions: Snapshot versions used to check evidence.
        analyze: Optional source analysis callback keyed by method ID.
        contexts: Optional per-candidate contexts keyed by cross ID.
    """
    if analyze is None:
        @cache
        def analyze(i):
            """Analyze a method once per verification pass."""
            return source_analysis.analyze(g.methods[i])

    files = g.file_nodes
    seeds = [analyze(i) for i in anchors]
    updated = {}
    for rows in groups.values():
        for n, (i, reasons, row) in enumerate(rows):
            context = contexts[row.cross_id] if contexts is not None else None
            sources = [analyze(j) for j in context['anchors']] if context is not None else seeds
            result = _verify(g, row, versions, files, analyze, sources, context=context)
            rows[n] = i, reasons, result
            updated[row.get('cross_id', row.candidate_id)] = result
    ranked['candidates'] = [updated[r.get('cross_id', r.candidate_id)] for r in ranked['candidates']]
