"""Freeze independent, unverified functional predictions without expanding the seed."""
from . import dedup, probe
from .models import Candidate
from .verification import verify_groups


def validate_input(data):
    """Reject fields that could reveal the answer before freezing a prediction."""
    allowed = {'bug_id', 'title', 'description', 'actual_behavior',
               'expected_behavior', 'input_data', 'repro_steps'}
    if not data.keys() <= allowed:
        raise ValueError('盲测只接受原始现象和输入，不接受已确认锚点、答案或复验材料')


def predict(g, loc, data, versions, *, static=False):
    """Freeze up to three navigation hypotheses without claiming verification."""
    ids = loc['seed_order'][:3]
    rows = {'predictions': [(i, [], Candidate(seed_id=data['bug_id'], code_node_id=i,
                                             repository=g.nodes[i]['properties'].get('source_project'),
                                             file_path=g.methods[i]['path'])) for i in ids]}
    if static and ids:
        verify_groups(g, ids, {'candidates': [r for _, _, r in rows['predictions']]}, rows, versions)
    predictions = []
    for i, _, row in rows['predictions']:
        method = g.methods[i]
        findings = dedup.deviations(row)
        prediction = dict(node=i, method=method['signature'], path=method['path'], line=method['start_line'],
                          status='unverified', error_condition='未知',
                          trigger_input=data.get('input_data', '未知'),
                          expected=data.get('expected_behavior', '未知'), control='未知')
        if len(findings) == 1 and not row.static_record.static_analysis['gaps']:
            finding, = findings
            prediction.update(error_condition=finding.get('trigger') or '未知', rule_node=finding['doc'],
                              source_line=finding['line'], basis='已对齐条款的静态假设，未执行')
            try:
                proposed, expected, control = probe.examples(finding)
            except (KeyError, TypeError, ValueError):
                pass
            else:
                prediction.update(proposed_input=proposed, proposed_expected=expected, control=control)
        predictions.append(prediction)
    return dict(format_version=1, stage='prediction', confirmed_bugs=0, tests_executed=False,
                graph_fingerprints=versions['fingerprints'],
                source_fingerprints={path: g.source_digests[g.source_root / relative]
                                     for path, relative in sorted(g.source_paths.items())},
                seed=data, predictions=predictions, gaps=g.notes)
