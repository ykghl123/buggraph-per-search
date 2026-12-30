"""Attribute supplied observations only. Never run a repair or change a candidate."""
import json


def canonical(value):
    """Serialize an observation deterministically, preserving JSON scalar types."""
    return json.dumps(value, sort_keys=True, allow_nan=False)


def observed_controls(expected, baseline):
    """Legacy replay omits the control names; derive them from passing baseline cases."""
    if not isinstance(expected, dict) or not isinstance(baseline, dict) or expected.keys() != baseline.keys():
        return []
    return [k for k, value in expected.items() if canonical(value) == canonical(baseline[k])]


def repair_category(verdict, case):
    """Classify observed behavior without asserting provenance.

    Args:
        verdict: Normalized aggregate observations and repair outcomes.
        case: Name of the input case being attributed.
    """
    if verdict.get('verdict') == 'behavior_only':
        if case in verdict['same_fix']:
            return 'IMPACT', verdict['seed_fix']
        for point, cases in verdict['independent_repairs'].items():
            if case in cases:
                return 'BUG', point
        if case in verdict['controls']:
            return 'CONTROL', None
    return 'LEAD', None


def classify(seed, expected=None, baseline=None, repairs=None, combined=None, controls=None):
    """Attribute observations only, including named passing controls.

    Args:
        seed: Input case that must reproduce the reported failure.
        expected: Mapping of case names to expected scalar or structured values.
        baseline: Optional unmodified observations for all cases.
        repairs: Mapping of independent fix points to observations.
        combined: Optional observations with all fixes applied.
        controls: Explicit names of normal input cases.
    """
    def unknown(reason):
        return dict(verdict='UNRESOLVED', reason=reason)

    if not (isinstance(expected, dict) and isinstance(seed, str) and seed in expected and
            isinstance(repairs, dict) and repairs and isinstance(controls, (list, tuple)) and controls):
        return unknown('缺少种子、预期、单点修复或正常对照')
    if not all(isinstance(k, str) and k.strip() for k in (*expected, *repairs, *controls)):
        return unknown('用例或修复点标识无效')
    cases = set(expected)
    if seed in controls or not set(controls) < cases:
        return unknown('正常对照与异常用例冲突')

    def normalize(row):
        if not isinstance(row, dict) or set(row) != cases:
            raise ValueError('missing observations')
        # Explicit JSON null is an output; missing keys are not. Preserve false vs 0.
        return {k: canonical(v) for k, v in row.items()}

    try:
        wanted, before, after = map(normalize, (expected, baseline, combined))
        singles = {point: normalize(row) for point, row in repairs.items()}
    except (TypeError, ValueError):
        return unknown('观测不完整或输出不是有效 JSON')
    bad = {c for c in cases if before[c] != wanted[c]}
    if cases - bad != set(controls):
        return unknown('基线失败范围与种子或正常对照不符')
    if any(row[c] != wanted[c] for row in [after, *singles.values()] for c in controls):
        return unknown('修复使正常对照发生偏差')
    if after != wanted:
        return unknown('组合修复仍有偏差')
    owners = {}
    for case in sorted(bad):
        if any(row[case] not in (wanted[case], before[case]) for row in singles.values()):
            return unknown('单点修复改变了其他失败输出，可能存在相互影响')
        points = [point for point, row in singles.items() if row[case] == wanted[case]]
        if len(points) != 1:
            return unknown('多个修复均有效或仅组合修复有效，归属不明确')
        owners[case] = points[0]
    origin = owners[seed]
    return dict(verdict='behavior_only', seed_fix=origin, controls=sorted(controls),
                same_fix=[c for c, p in owners.items() if p == origin and c != seed],
                independent_repairs={p: [c for c in owners if owners[c] == p]
                                     for p in sorted(set(owners.values()) - {origin})})
