"""Separate recall identity, verification context and repair attribution."""
from collections import defaultdict
from dataclasses import dataclass, replace
from enum import StrEnum
from hashlib import sha256
import json

from .dimension_recall import describe
from .evidence_policy import verified_root_key
from .models import UNKNOWN, Classification, EvidenceLevel, EvidenceType, VerificationStatus


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def digest(value):
    return sha256(canonical(value).encode()).hexdigest()


def identity(row, snapshot=None):
    """A target hypothesis, not a parent, a traversal or a verification attempt."""
    scope = {k: row[k] for k in ('repository', 'code_node_id', 'file_path', 'trigger_condition',
                                'error_mechanism') if k in row}
    info = row.get('fusion', {})
    scope.update(batch=snapshot, snapshot=info.get('snapshot'))
    # Feature routes also carry unscoped copies of clauses. Only target citations
    # have a direct flag in fusion; standalone candidates can supply plain rules.
    rules = {canonical({k: r[k] for k in ('id', 'stable_key', 'text', 'scope', 'snapshot', 'kind', 'field', 'value', 'minimum') if k in r})
             for r in row.business_rules if r.get('direct', 'fusion' not in row)}
    scope['rules'] = sorted(rules)
    if not rules and row.trigger_condition is UNKNOWN and row.error_mechanism is UNKNOWN:
        # No contract: do not equate unspecified conditions from unrelated incoming paths.
        scope['context'] = sorted({canonical(p['steps'][-1]) for paths in row.graph_paths.values()
                                   for p in paths if p['steps']})
        scope['signals'] = sorted({canonical({k: v for k, v in o['signals'].items() if k != 'S5'})
                                   for o in info.get('observations', [])})
    return digest(scope)


def merge(first, other):
    if first.cross_id is UNKNOWN or first.cross_id != other.cross_id:
        raise ValueError('不能合并不同的跨轮假设')
    # Keep the first admission score and history. Later hits only add provenance.
    joined = first.merge_recall(replace(other, seed_id=first.seed_id))
    info = dict(first.fusion)
    for key in ('calls', 'cross_from', 'features', 'observations'):
        values = {canonical(v): v for row in (first, other) for v in row.fusion[key]}
        info[key] = [values[k] for k in sorted(values)]
    if first.report_group is UNKNOWN:
        for key in ('independent', 'same_feature', 'test'):
            info[key] |= other.fusion[key]
    contexts = {canonical(c): c for r in (first, other) for c in r.business_context}
    rules = {canonical(rule): rule for r in (first, other) for rule in r.business_rules}
    parents = sorted(set(first.parent_ids) | set(other.parent_ids))
    return replace(joined, parent_ids=parents, fusion=info,
                   business_context=list(contexts.values()), business_rules=list(rules.values()),
                   call_chain_regression=first.call_chain_regression or other.call_chain_regression)


class Attribution(StrEnum):
    CONFIRMED_SHARED = 'CONFIRMED_SHARED'
    CONFIRMED_INDEPENDENT = 'CONFIRMED_INDEPENDENT'
    POSSIBLE_SHARED = 'POSSIBLE_SHARED'
    UNRESOLVED = 'UNRESOLVED'


@dataclass(frozen=True)
class RootCauseGroup:
    root_cause_id: str
    root_cause: str
    repository: str | None
    fix_point: str | None
    error_condition: object
    affected_candidates: list
    affected_entries: list
    affected_features: list
    evidence: list
    independent_fix: bool | None
    attribution_status: Attribution
    attribution_reason: str


def deviations(row):
    record = row.static_record
    if not record:
        return []
    data = record.static_analysis
    return [f for f in data['findings'] if f['level'] == 'E2' and f['conclusion'] == 'INCONSISTENT'
            and not f['gap']] if isinstance(data, dict) else []


def known(value):
    return isinstance(value, str) and value.strip().lower() not in ('', '?', '-', 'unknown', '待确认', '未知', 'none', 'null', 'todo', 'n/a')


def confirmed(row):
    return (row.classification == Classification.BUG and row.verification_status == VerificationStatus.VERIFIED
            and row.evidence_level == EvidenceLevel.E3 and row.independent_fix is True
            and all(known(x) for x in (row.fix_point, row.independent_fix_reason, row.root_cause)))


def group_roots(rows, g=None):
    """One hypothesis per unresolved target; only a concrete shared location links entries."""
    buckets = defaultdict(list)
    for r in rows:
        if r.classification == Classification.CONTROL:
            continue
        findings = deviations(r)
        point = r.fix_point if known(r.fix_point) else None
        if not point and len(findings) == 1 and r.classification == Classification.LEAD:
            point = f"{r.file_path}:{findings[0]['line']}"
        condition = r.get('trigger_condition', findings[0].get('trigger') if len(findings) == 1 else None)
        key = dict(repository=r.get('repository'), snapshot=r.get('fusion', {}).get('snapshot'), point=point)
        if confirmed(r) or (point and r.classification == Classification.IMPACT):
            runtime = r.verification_history[-1]
            snapshot = next((e.snapshot for e in runtime.evidence
                             if e.evidence_type == EvidenceType.RUNTIME and e.confirmed), key['snapshot'])
            key = dict(verified=verified_root_key(key['repository'], snapshot, point))
            point = key['verified'][-1]
        elif point and condition is not None and r.independent_fix is not True:
            key.update(condition=condition, mechanism=r.get('error_mechanism'), impact=r.classification == Classification.IMPACT)
        else:
            key['unresolved'] = r.get('cross_id', r.candidate_id)
        buckets[digest(key)].append((r, point, condition))

    groups = []
    for gid, members in sorted(buckets.items()):
        members.sort(key=lambda m: not confirmed(m[0]))
        r, point, condition = members[0]
        ids, entries, features, evidence = [], set(), set(), []
        for target, _, _ in members:
            ids.append(target.get('cross_id', target.candidate_id))
            entries.add(target.code_node_id)
            features.update(target.get('fusion', {}).get('features', []))
            for f in deviations(target):
                evidence.append(dict(doc=f['doc'], method=target.code_node_id, line=f['line']))
            if g and point and len(deviations(target)) == 1:
                for j, k in g.neighbors(target.code_node_id, {'CALLS'}, 'in'):
                    path = describe(g, g.path([j, target.code_node_id], [k]))
                    step = path['steps'][0]
                    if (j in g.methods and not path['unreviewed'] and not path['inferred'] and step.get('confidence') != 0
                            and ('trigger_condition' not in step or canonical(step['trigger_condition']) == canonical(condition))):
                        entries.add(j)
                        evidence.append(dict(caller=j, edge=k, target=target.code_node_id))
        status, reason, independent = Attribution.UNRESOLVED, '缺少独立修复观测，不能确认归属', None
        if confirmed(r):
            status, reason, independent = Attribution.CONFIRMED_INDEPENDENT, r.independent_fix_reason, True
        elif all(t.classification == Classification.IMPACT for t, _, _ in members) and point:
            status, reason, independent = Attribution.CONFIRMED_SHARED, '已验证的共享修复影响', False
        elif point and len(entries) > 1:
            status, reason = Attribution.POSSIBLE_SHARED, '多个入口指向同一待核实位置，未做修复实验'
        groups.append(RootCauseGroup(gid, r.get('root_cause', '待核实'), r.get('repository'), point,
                                     condition, ids, sorted(entries), sorted(features), evidence,
                                     independent, status, reason))
    return groups
