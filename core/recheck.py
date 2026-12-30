"""One task-local verification budget. A failed check is not a failed business assertion."""
from collections import Counter
import subprocess

from . import dedup, independence, probe
from .models import UNKNOWN, Classification, Evidence, EvidenceType, VerificationRecord, VerificationStatus as Status


def requested(args):
    options = dict(verify_rounds=(1, 20), max_verify_candidates=(10, 500), verify_timeout=(30, 600))
    name = getattr(args, 'test_adapter', None)
    if getattr(args, 'verify', 'off') != 'dynamic':
        if name is not None or any(hasattr(args, k) for k in options):
            raise ValueError('动态参数需要 --verify dynamic')
        return None
    values = {}
    for key, (default, maximum) in options.items():
        value = getattr(args, key, default)
        if type(value) is not int or not 1 <= value <= maximum:
            raise ValueError(f"--{key.replace('_', '-')} 必须为 1 至 {maximum}")
        values[key] = value
    return Recheck(
        adapter=probe.resolve(name),
        rounds=values['verify_rounds'],
        maximum=values['max_verify_candidates'],
        timeout=values['verify_timeout'],
    )


def _attribution(request, obs):
    # Only a reviewed runner may supply repair observations tied to this exact case.
    proof = obs.get('repair')
    if not isinstance(proof, dict) or not all(dedup.known(proof.get(k)) for k in ('root_cause', 'fix_point', 'reason')):
        return {}
    case = request['candidate_id']
    fields = {k: proof.get(k) for k in ('seed', 'expected', 'baseline', 'combined', 'repairs', 'controls')}
    verdict = independence.classify(**fields)
    if verdict['verdict'] != 'behavior_only' or case == fields['seed'] or case not in fields['expected']:
        return {}
    control = proof.get('control_id')
    if control not in verdict['controls'] or dedup.canonical(fields['expected'][control]) != dedup.canonical(obs['control_actual']):
        return {}
    if (dedup.canonical(fields['expected'][case]) != dedup.canonical(request['expected']) or
            dedup.canonical(fields['baseline'][case]) != dedup.canonical(obs['actual'])):
        return {}
    point = proof['fix_point']
    category, verified_point = independence.repair_category(verdict, case)
    if category not in ('BUG', 'IMPACT') or point != verified_point:
        return {}
    return dict(root_cause=proof['root_cause'], fix_point=point, independent_fix=category == 'BUG',
                independent_fix_reason=proof['reason'], classification=Classification(category))


def _blocked(row, reason, number=1, request=None, details=None, status=Status.BLOCKED):
    record = VerificationRecord(round=number, verification_type='dynamic', observation=details or {},
                                test_input=request['input'] if request else UNKNOWN,
                                expected_result=request['expected'] if request else UNKNOWN,
                                control=request['control'] if request else UNKNOWN,
                                blocked_reason=reason, conclusion=status)
    return row.with_verification(record)


class Recheck:
    def __init__(self, adapter, rounds, maximum, timeout):
        self.adapter, self.rounds, self.maximum, self.timeout = adapter, rounds, maximum, timeout
        self.cache = {}
        self.stats = dict(adapter=adapter.name, rounds=rounds, maximum=maximum, timeout=timeout,
                          used=0, attempts=0, clipped=0, reused=0, statuses=Counter(), reasons=Counter())

    def apply(self, ranked, groups):
        entries = [(items, n, item) for items in groups.values() for n, item in enumerate(items)]
        updated = {}
        for items, n, (i, reasons, row) in sorted(entries, key=lambda t: not bool(dedup.deviations(t[2][2]))):
            if row.classification == Classification.CONTROL:
                continue
            result = _blocked(row, '测试入口不作为业务目标') if '测试覆盖' in reasons else self.check(row)
            items[n] = i, reasons, result
            updated[row.get('cross_id', row.candidate_id)] = result
            self.stats['statuses'][result.verification_status.value] += 1
            if result.verification_history[-1].blocked_reason:
                self.stats['reasons'][result.verification_history[-1].blocked_reason] += 1
        ranked['candidates'] = [updated.get(r.get('cross_id', r.candidate_id), r) for r in ranked['candidates']]

    def check(self, row):
        if row.get('fusion', {}).get('test') or '测试覆盖' in row.recall_channels:
            return _blocked(row, '测试入口不作为业务目标')
        try:
            request = probe.request_for(row)
        except ValueError as exc:
            return _blocked(row, str(exc))
        key = dedup.digest([request, row.get('cross_id'), row.static_record.static_analysis, self.rounds])
        if key in self.cache:
            self.stats['reused'] += 1
            return self.cache[key]
        if self.adapter.reason:
            return _blocked(row, self.adapter.reason, request=request, details=dict(request=dict(request, round=1)))
        if self.stats['used'] >= self.maximum:
            self.stats['clipped'] += 1
            return _blocked(row, '动态验证预算已用尽', request=request)
        self.stats['used'] += 1
        observations = []
        for number in range(1, self.rounds + 1):
            self.stats['attempts'] += 1
            query = dict(request, round=number)
            try:
                reply = self.adapter.observe(query, self.timeout)
            except subprocess.TimeoutExpired:
                reply = dict(error='适配器超时')
            except (OSError, subprocess.SubprocessError, ValueError, TypeError, OverflowError) as exc:
                reply = dict(error=str(exc) if type(exc) is ValueError else '适配器执行失败或响应无效')
            observations.append(dict(reply, request=query))
        result = self._finish(row, request, observations)
        self.cache[key] = result
        return result

    def _finish(self, row, request, observations):
        errors = [o['error'] for o in observations if 'error' in o]
        signatures = {dedup.canonical([o.get(k) for k in ('actual', 'control_actual', 'environment', 'source',
                      'simulated', 'version', 'initial_state', 'counter_review', 'repair')]) for o in observations if 'error' not in o}
        last = observations[-1]
        trusted = not errors and bool(self.adapter.command) and all(o['simulated'] is False for o in observations)
        verdict, reason, changes = Status.BLOCKED, None, {}
        if len(signatures) > 1 or (errors and signatures):
            verdict, reason = Status.UNSTABLE, '复验输出、环境或证据不一致'
        elif errors:
            reason = errors[0]
        elif last.get('version') != request['snapshot']:
            reason = '实际运行版本与目标快照不符'
        elif dedup.canonical(last['control_actual']) != dedup.canonical(request['control']['expected']):
            reason = '正常对照失败'
        elif not trusted:
            reason = '模拟或离线观测仅供核查，不能确认真实执行'
        elif dedup.canonical(last['actual']) == dedup.canonical(request['expected']):
            verdict, reason = Status.REJECTED, '目标输入符合预期，正常对照通过，仅排除此假设'
        else:
            review = last.get('counter_review')
            directions = {c['direction'] for f in dedup.deviations(row) for c in f['checks']}
            if not isinstance(review, dict) or not directions or set(review) != directions or not all(
                    isinstance(v, dict) and v.get('excluded') is False and dedup.known(v.get('evidence')) for v in review.values()):
                verdict, reason = Status.RUNTIME_FAILED, '已有异常观测，反证核查不完整或冲突'
            else:
                verdict = Status.VERIFIED
                changes = _attribution(request, last)
        for n, obs in enumerate(observations, 1):
            final = n == self.rounds
            status = verdict if final else Status.BLOCKED if 'error' in obs else Status.UNVERIFIED
            evidence, counters = (), ()
            actual = UNKNOWN
            if 'error' not in obs:
                actual = obs['actual']
                obs['matches_expected'] = dedup.canonical(actual) == dedup.canonical(request['expected'])
                obs['control_passed'] = dedup.canonical(obs['control_actual']) == dedup.canonical(request['control']['expected'])
                common = dict(source=obs['source'], associated_node=row.code_node_id, snapshot=obs.get('version'),
                              simulated=obs['simulated'], checked=bool(self.adapter.command) and not obs['simulated']
                              and obs.get('version') == request['snapshot'])
                evidence = (Evidence(EvidenceType.RUNTIME, content=dedup.canonical(actual), **common),
                            Evidence(EvidenceType.CONTROL, content=dedup.canonical(obs['control_actual']), **common))
                if status == Status.VERIFIED:
                    counters = (Evidence(EvidenceType.COUNTER, content=dedup.canonical(obs['counter_review']), **common),)
            record = VerificationRecord(round=n, verification_type='dynamic', test_input=request['input'],
                expected_result=request['expected'], actual_result=actual, evidence=evidence, counter_evidence=counters,
                control=dict(request['control'], **({'actual': obs['control_actual']} if 'control_actual' in obs else {})),
                observation=obs, conclusion=status, blocked_reason=reason if final else obs.get('error'))
            if final and trusted and verdict in (Status.REJECTED, Status.VERIFIED, Status.RUNTIME_FAILED):
                changes.update(actual_behavior=actual, expected_behavior=request['expected'])
            row = row.with_verification(record, **(changes if final else {}))
        return row
