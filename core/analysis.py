"""Local text retrieval, anchor validation and static defect profile."""
from collections import defaultdict
from types import SimpleNamespace
import json
import re

from .anchor_resolver import resolve


def tokens(text):
    text = re.sub(r'([a-z])([A-Z])', r'\1 \2', text).lower()
    words = set(re.findall('[a-z]{2,}|[0-9]{2,}', text))
    for group in re.findall('[一-龥]+', text):
        words.update(group[j:j + 2] for j in range(len(group) - 1))
    return words - {'get', 'set', 'the', 'and', 'is', '实际', '预期', '应该', '异常', '错误', '返回'}


def validate(seed):
    for key in ('bug_id', 'title'):
        if not isinstance(seed.get(key), str) or not seed[key].strip():
            raise ValueError(f'请提供非空 {key}')
    for key in ('expected_behavior', 'actual_behavior'):
        if key not in seed or isinstance(seed[key], str) and not seed[key].strip():
            raise ValueError(f'请提供 {key}，不能从图谱猜测')
    if not isinstance(seed.get('description', ''), str):
        raise ValueError('description 须为字符串')
    anchors = seed.get('confirmed_anchors', [])
    if not isinstance(anchors, list) or len(anchors) > 8:
        raise ValueError('confirmed_anchors 须为最多 8 项的数组')
    normalized = []
    for a in anchors:
        if not isinstance(a, dict):
            raise ValueError('每个锚点必须是对象')
        fields = ('code_node_id', 'repository', 'file_path', 'method_name', 'snippet',
                  'start_line', 'end_line', 'root_cause')
        for key in fields:
            value = a.get(key)
            if value is None:
                continue
            if key in ('code_node_id', 'start_line', 'end_line'):
                if type(value) is not int or (key != 'code_node_id' and value < 1):
                    raise ValueError('锚点编号或行号范围无效')
            elif not isinstance(value, str) or not value.strip():
                raise ValueError(f'锚点 {key} 不能为空')
        normalized.append(SimpleNamespace(**{k: a.get(k) for k in fields}))
    return SimpleNamespace(title=seed['title'], description=seed.get('description') or '',
                           expected_behavior=seed['expected_behavior'], confirmed_anchors=normalized)


def business_values(value):
    if isinstance(value, dict):
        for key, item in value.items():
            if key != 'prd_version':
                yield from business_values(item)
    elif isinstance(value, list):
        for item in value:
            yield from business_values(item)
    elif isinstance(value, str) and 3 <= len(value) <= 40:
        yield value


def text_rules(g, seed):
    expected = seed['expected_behavior']
    version = expected.get('prd_version') if isinstance(expected, dict) else None
    values = set(business_values(expected))
    query = tokens(seed['title'] + ' ' + json.dumps(expected, ensure_ascii=False))
    matches = []
    for i, text in g.docs.items():
        p = g.nodes[i]['properties']
        terms = tokens(text)
        overlap = query & terms
        if len(overlap) >= 3:
            version_hit = bool(version and str(version).lower() in (str(p.get('path', '')) + text).lower())
            hits = sum(value in text for value in values)
            matches.append((hits, version_hit, len(overlap) ** 2 / len(terms), i))
    result = {}
    for *_, i in sorted(matches, reverse=True):
        result.setdefault(re.sub(r'\W', '', g.docs[i]), i)
        if len(result) == 2:
            break
    return list(result.values())


def locate(g, seed, data):
    if seed.confirmed_anchors:
        return resolve(g, seed)
    text = json.dumps([data.get(k) for k in ('title', 'description', 'repro_steps',
                      'expected_behavior', 'actual_behavior')], ensure_ascii=False)
    identifiers = set(re.findall(r'[a-zA-Z_$][a-zA-Z0-9_$]*', text))
    query = tokens(text)
    scores = defaultdict(float)
    for i in g.usable:
        name = g.methods[i]['name']
        overlap = query & tokens(name)
        if name in identifiers:
            scores[i] += 100
        if len(overlap) >= 2:
            scores[i] += min(20, 3 * len(overlap))
    for d, links in g.cross.items():
        shared = query & tokens(g.docs[d])
        if len(shared) >= 2:
            for i, k, confidence in links:
                if i in g.usable and g.edges[k]['type'] == 'IMPLEMENTED_BY' and confidence:
                    scores[i] = max(scores[i], min(12, len(shared)) * 2 * confidence)
    best = max(scores.values(), default=0)
    tied = sorted(i for i, v in scores.items() if v == best)
    if len(tied) > 3 or not tied:
        g.notes.append(f'文本定位有 {len(tied)} 个最佳入口，请补充文件路径和方法名或行号。')
        tied = []
    roots = [dict(code_node_id=i, method_name=g.methods[i]['signature'], evidence_lines=[],
                  root_cause_explanation='', confirmed=False) for i in tied]
    return dict(roots=roots, seed_order=tied, rules={})


def describe(loc, data):
    actual = data['actual_behavior']
    if isinstance(actual, dict) and actual.get('missing_labels'):
        mechanism = '集合缺项：检查声明、分组、过滤及转换'
    elif any(isinstance(v, bool) for v in (actual, data['expected_behavior'])):
        mechanism = '布尔状态偏差：检查显式值、默认值和回填'
    else:
        mechanism = '按输入、业务判断和输出转换定位首次偏差'
    causes = [r['root_cause_explanation'] for r in loc['roots'] if r['root_cause_explanation']]
    return dict(anchors=list(dict.fromkeys(loc['seed_order'])), static_feature_queries=[],
                code_mechanism='；'.join(causes), hypothesis=mechanism,
                business_invariant=data['expected_behavior'], preconditions=data.get('repro_steps', []))


