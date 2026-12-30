"""Structured fission plan (plan.json) and its table-based RD report.

``build`` turns the grouped candidates into plain JSON data with a rule-based
A/B/C tier, relation, feature and impact text.  ``render`` produces the RD
report from that data plus optional model verdicts, so step 2 can re-render
without reloading the graphs.
"""
from pathlib import Path
import re

from .gap_recall import DOWNSTREAM, OUTLIER, SIBLING as SIBLING_CALL, SIBLING_CHILD, TEXT_CALLER
from .inputs import pending
from .leads import test_target
from .report import advice, paired_checks

CALL_UP, CALL_DOWN = '上游调用', '下游依赖'
SIBLING = {'同属实现', '同级结构', 'SIBLING_AND_SYMMETRY', '覆写方法', '结构指纹相同', '共享字段'}
BUSINESS = {'业务功能', 'BUSINESS_FEATURE', '同一契约', '关联需求', '规则横向', 'PRD_RULE_LATERAL',
            '实体数据流', 'ENTITY_DATA_FLOW', 'F1', 'F2', 'F3', 'F4', 'F5', 'F6'}
SIMILAR = {'名称相似', '源码特征', '名称特征', 'STATIC_PATTERN_CLONE', 'S1', 'S2', 'S3', 'S4', 'S5', 'S6'}
TEST = {'测试覆盖', '用例覆盖'}
KINDS = ('直接调用方', '同类实现', '业务功能关联', '间接调用方', '下游依赖', '待审调用', '弱关联', '测试覆盖')
TIERS = {'A': '直接继承种子结果或同类实现，优先验证',
         'B': '业务或调用链关联，需要核对契约，不宜直接判定为 Bug',
         'C': '低优先级或误报风险较高'}
IMPACT = {
    '直接调用方': '直接使用种子方法的返回值，种子缺陷会原样传到该入口。',
    '同类实现': '与种子同类、写法相近，可能存在同样的遗漏，需按其自身规则核对。',
    '业务功能关联': '与种子同属一项业务功能，需核对是否遵守同一条规则。',
    '间接调用方': '经多层调用使用种子结果，可能间接受影响。',
    '下游依赖': '种子调用的下游方法，需区分传参错误与返回偏差。',
    '待审调用': '调用关系未经审核，先确认调用是否真实存在。',
    '弱关联': '仅有名称、结构或共用依赖相似，缺少业务规则证据，误报风险较高。',
    '测试覆盖': '测试方法，仅作覆盖参考，不作为业务实现缺陷。',
}
VERDICTS = {'CONFIRMED': '确认存在', 'SUSPECTED': '疑似', 'NOT_BUG': '不存在', 'INSUFFICIENT': '证据不足'}
RELATIONS = {'PROPAGATED': '随种子修复', 'INDEPENDENT': '独立缺陷', 'NONE': ''}
REL = {'CALLS': '调用', '<CALLS': '被调用', 'DEFINES_METHOD': '定义', '<DEFINES_METHOD': '属于',
       'DEFINES_FUNCTION': '定义', '<DEFINES_FUNCTION': '属于', 'IMPLEMENTED_BY': '实现于',
       '<IMPLEMENTED_BY': '实现', 'NAME_SIMILARITY': '名称相似', 'AST_FINGERPRINT': '结构相同',
       '~source_implements': '推断:源码实现', '~text_caller': '推断:源码调用'}
MAX_SOURCE = 200
_SECRET = re.compile(r'(?i)(\b(?:password|passwd|api[_-]?key|token|secret|authorization)\b["\s]*[:=]\s*)'
                     r'("[^"]*"|(?:Bearer\s+)?[^\s,;]+)')


def clean(value, limit=None):
    """Normalize text, redact credentials and optionally truncate it."""
    text = value if isinstance(value, str) else repr(value)
    text = _SECRET.sub(r'\1[已隐藏]', ' '.join(text.split()))
    return text if limit is None or len(text) <= limit else text[:limit] + '…'


def redact(line):
    """Redact credential-like values from one source line."""
    return _SECRET.sub(r'\1[已隐藏]', line)


def _name(g, n):
    """Resolve a graph node to a readable method or document name."""
    if n in g.methods:
        m = g.methods[n]
        return f"{m['owner']}.{m['name']}" if m['owner'] else m['name']
    if n in g.docs:
        return f'PRD#{g.doc_ids.get(n, n)}'
    return g.nodes.get(n, {}).get('properties', {}).get('name') or f'#{n}'


def _route_text(g, route):
    """Render a graph route as readable relationship text."""
    parts = [_name(g, route.nodes[0])]
    for kind, n in zip(route.kinds, route.nodes[1:]):
        label = REL.get(kind) or ('推断:' if kind.startswith('~') else '') + kind.strip('~<')
        parts.append(f'—{label}→ {_name(g, n)}')
    return ' '.join(parts) + ('（待审）' if route.pending else '')


def _rule(g, d):
    """Build a sanitized requirement-evidence record."""
    p = g.nodes[d]['properties']
    return dict(id=d, prd=g.doc_ids.get(d), path=p.get('path'), line=p.get('start_line'),
                text=clean(p.get('evidence') or p.get('source_text') or p.get('name') or '', 300),
                pending=bool(pending(p)))


def _rules(g, docs, limit=3):
    """Collect distinct requirement rules up to the requested limit."""
    seen, result = set(), []
    for d in docs:
        if d not in g.nodes:
            continue
        rule = _rule(g, d)
        key = re.sub(r'\W', '', str(rule['text']))
        if key and key not in seen:
            seen.add(key)
            result.append(rule)
        if len(result) == limit:
            break
    return result


class _Source:
    """Read method spans from the authorized source root; fall back to graph lines."""

    def __init__(self, g):
        self.g, self.files = g, {}

    def __call__(self, i):
        g, m = self.g, self.g.methods[i]
        start, end = m['start_line'], m['end_line']
        rel = g.source_paths.get(m['path']) if g.source_root and not g.revision else None
        lines = None
        if rel is not None:
            if rel not in self.files:
                try:
                    self.files[rel] = (g.source_root / rel).read_text(encoding='utf-8').splitlines()
                except (OSError, UnicodeError):
                    self.files[rel] = None
            if self.files[rel] is not None:
                lines = self.files[rel][start - 1:end]
        if lines is None and m.get('lines'):
            lines = [m['lines'].get(n, '') for n in range(start, end + 1)]
        if not lines:
            return None
        return dict(start=start, lines=[redact(x) for x in lines[:MAX_SOURCE]],
                    truncated=len(lines) > MAX_SOURCE)


def classify(g, anchors, i, reasons):
    """Classify a candidate by its relationship to the seed methods."""
    keys = set(reasons)
    up = [len(r.kinds) for k, r in reasons.items() if k == CALL_UP]
    depth = min(up) if up else None
    owners = {g.methods[a]['owner'] for a in anchors if a in g.methods}
    same_owner = bool(g.methods[i]['owner']) and g.methods[i]['owner'] in owners
    if keys & TEST or test_target(g, i, reasons):
        return '测试覆盖', 'C', depth
    if depth == 1:
        return '直接调用方', 'A', depth
    if TEXT_CALLER in keys:
        return '直接调用方', 'A', 1  # call site found in source; the graph lacks this CALLS edge
    if OUTLIER in keys or (same_owner and SIBLING_CALL in keys):
        return '同类实现', 'A', depth
    if same_owner and keys & SIBLING and '名称相似' in keys:
        return '同类实现', 'A', depth
    if keys & BUSINESS:
        return '业务功能关联', 'B', depth
    if depth:
        return '间接调用方', 'B', depth
    if keys & {SIBLING_CALL, SIBLING_CHILD}:
        return '同类实现', 'B', depth
    if DOWNSTREAM in keys:
        return '下游依赖', 'B', depth
    if CALL_DOWN in keys:
        return '下游依赖', 'B', depth
    if keys & SIBLING and keys & SIMILAR:
        return '同类实现', 'B', depth  # sibling plus a code-shape match; sibling alone is too broad
    if '待审调用' in keys:
        return '待审调用', 'C', depth
    return '弱关联', 'C', depth


def _primary(reasons, kind):
    """Choose the most relevant graph route for a candidate kind."""
    order = {'直接调用方': [CALL_UP, TEXT_CALLER], '间接调用方': [CALL_UP], '下游依赖': [CALL_DOWN, DOWNSTREAM],
             '同类实现': [OUTLIER, SIBLING_CALL, SIBLING_CHILD, '同属实现', *sorted(SIBLING), '名称相似'],
             '业务功能关联': sorted(BUSINESS)}
    for key in order.get(kind, []):
        if key in reasons:
            return reasons[key]
    return next(iter(reasons.values()), None)


def _feature(row, rules, kind=None, seed_features=()):
    """Infer a concise business feature from graph context."""
    # Callers inherit the seed's business; siblings must be described by their own rules.
    if kind in ('直接调用方', '间接调用方') and seed_features:
        return clean(seed_features[0] + '（经调用链）', 60)
    for context in row.business_context:
        feature = context.get('feature') or {}
        name = feature.get('name') or feature.get('text') if isinstance(feature, dict) else feature
        if isinstance(name, str) and name.strip():
            return clean(name.strip(' *'), 60)
    if rules:
        return clean(re.sub(r'[*`#<>]|br/', '', rules[0]['text']).strip(), 60)
    return '与种子同类，需核对其自身规则' if kind == '同类实现' else ''


def _static(row):
    """Format the static-analysis conclusion and deviation count."""
    record = row.static_record
    if not record:
        return None
    findings = record.static_analysis.get('findings', [])
    deviations = sum(f.get('conclusion') == 'INCONSISTENT' for f in findings)
    return f"{record.conclusion.value} · {row.evidence_level.value}" + (f' · 静态偏差 {deviations}' if deviations else '')


def seed_focus(data, rules):
    """Build a short business label from the seed bug and its rules."""
    """Short business label of the seed, e.g. 虚假诱导营销广告·限时性营销广告（370105）."""
    expected, actual = data.get('expected_behavior'), data.get('actual_behavior')
    parts = []
    for value in (actual, expected):
        if isinstance(value, dict):
            if isinstance(value.get('category'), str) and value['category'] not in parts:
                parts.append(value['category'])
            labels = value.get('missing_labels') or value.get('labels')
            if isinstance(labels, list):
                parts += [x for x in labels if isinstance(x, str) and x not in parts]
    if not parts:
        return ''
    codes = []
    for label in parts[1:]:
        found = sorted({m for r in rules for m in re.findall(r'(\d+)\s*[:：]\s*' + re.escape(label), r['text'])},
                       key=len)
        codes += found[:1]
    return '·'.join(parts[:3]) + (f"（{'、'.join(codes)}）" if codes else '')


def assign_keys(plan):
    """Sort candidates and assign stable tier-prefixed keys."""
    order = {k: n for n, k in enumerate(KINDS)}
    counters = {}
    plan['candidates'].sort(key=lambda c: (c['tier'], order.get(c['kind'], 99),
                                           -(c['score'] if c['score'] is not None else -1), c['node']))
    for c in plan['candidates']:
        counters[c['tier']] = counters.get(c['tier'], 0) + 1
        c['key'] = f"{c['tier']}{counters[c['tier']]}"
    return plan


def build(g, data, loc, profile, hints, ranked, groups, added, *, strategy, verify):
    """Build the structured seed and candidate plan from graph analysis."""
    anchors = profile['anchors']
    source = _Source(g)
    roots = {r['code_node_id']: r for r in loc.get('roots', [])}
    supplied = data.get('confirmed_anchors') or []
    seed_rules = _rules(g, [m['rule']['id'] for m in loc.get('feature_mapping', [])] + list(hints), 4)
    focus = seed_focus(data, seed_rules)
    seed_anchors = []
    for n, a in enumerate(anchors):
        m = g.methods[a]
        props = g.nodes[a]['properties']
        cause = roots.get(a, {}).get('root_cause_explanation') or (
            supplied[n].get('root_cause', '') if n < len(supplied) else '')
        seed_anchors.append(dict(node=a, method=m['name'], signature=m['signature'], file=m['path'],
                                 start=m['start_line'], end=m['end_line'],
                                 repository=props.get('source_project') or Path(m['path']).parts[0],
                                 root_cause=clean(cause, 600), source=source(a),
                                 rules=_rules(g, sorted(g.rules.get(a, ())), 3)))
    candidates, seen = [], set(anchors)
    for group_name, rows in groups.items():
        for i, reasons, row in rows:
            if i in seen or i not in g.methods:
                continue
            seen.add(i)
            kind, tier, depth = classify(g, anchors, i, reasons)
            docs = [c['rule']['id'] for c in row.business_context]
            docs += [r.nodes[-2] for r in reasons.values() if len(r.nodes) > 1 and r.nodes[-2] in g.docs]
            docs += sorted(g.rules.get(i, ()))
            rules = _rules(g, docs)
            m = g.methods[i]
            props = g.nodes[i]['properties']
            route = _primary(reasons, kind)
            impact = IMPACT[kind]
            if kind == '间接调用方':
                impact = f'经 {depth} 层调用使用种子结果，可能间接受影响。'
            candidates.append(dict(
                node=i, tier=tier, tier_rule=tier, kind=kind, depth=depth, group=group_name,
                method=m['name'], owner=m['owner'], signature=m['signature'], file=m['path'],
                start=m['start_line'], end=m['end_line'],
                repository=props.get('source_project') or Path(m['path']).parts[0],
                score=row.score if isinstance(row.score, (int, float)) else None,
                reasons=list(reasons), route=_route_text(g, route) if route else '',
                rules=rules, feature=_feature(row, rules, kind, [focus] if focus else []),
                impact=impact, static=_static(row),
                source=source(i) if tier in ('A', 'B') else None))
    seed = dict(bug_id=data['bug_id'], title=data['title'], description=data.get('description'), focus=focus,
                expected=data['expected_behavior'], actual=data['actual_behavior'],
                repro_steps=data.get('repro_steps'), input_data=data.get('input_data'),
                anchors=seed_anchors, rules=seed_rules, hypothesis=profile.get('hypothesis', ''),
                advice=advice(data),
                paired_checks=paired_checks(g, data, [m['rule']['id'] for m in loc.get('feature_mapping', [])] + list(hints)))
    run = dict(strategy=strategy, verify=verify, mode='source' if g.source_root else 'graph',
               source_root=str(g.source_root) if g.source_root else None,
               recalled=ranked.get('unique_recalled', 0), shortlist=len(ranked.get('candidates', [])),
               groups={k: len(v) for k, v in groups.items()}, added_relations=added, notes=list(g.notes))
    plan = dict(version=1, seed=seed, run=run, candidates=candidates,
                llm=dict(annotate=None, verify=None))
    return assign_keys(plan)


# ---------------------------------------------------------------- rendering


def _cell(value):
    """Escape a value for inclusion in a Markdown table cell."""
    return clean(value or '').replace('|', '\\|') or '—'


def _code(value):
    """Format sanitized text as inline Markdown code."""
    return '`' + clean(value).replace('`', 'ˋ') + '`'


def verdict_label(v):
    """Format a verdict and its relationship for display."""
    if not v:
        return '未复核'
    label = VERDICTS[v['verdict']]
    relation = RELATIONS.get(v.get('relation') or 'NONE', '')
    return f'{label}·{relation}' if relation and v['verdict'] in ('CONFIRMED', 'SUSPECTED') else label


def _cite(rule):
    """Format a requirement rule as a report citation."""
    where = f"{rule['path'] or '?'}:{rule['line'] or '?'}"
    return f"PRD #{rule['prd']} {_code(where)} {_code(rule['text'][:160])}" + ('（待审）' if rule['pending'] else '')


def _fmt(value):
    """Serialize non-string values for report display."""
    if isinstance(value, str):
        return value
    import json
    return json.dumps(value, ensure_ascii=False)


def _lang(path):
    """Return the report code-fence language for a source path."""
    return {'.java': 'java', '.py': 'python', '.ts': 'typescript', '.tsx': 'tsx', '.js': 'javascript',
            '.jsx': 'jsx', '.vue': 'vue'}.get(Path(path).suffix, '')


def _seed_section(plan, verdicts):
    """Render the seed bug, supporting evidence and conclusion."""
    seed, run = plan['seed'], plan['run']
    lines = ['## 1. 文档结论', '', '### 种子 Bug', '',
             f"- **Bug ID**：{seed['bug_id']}", f"- **标题**：{clean(seed['title'])}",
             f"- **预期**：{_code(_fmt(seed['expected']))}", f"- **实际**：{_code(_fmt(seed['actual']))}"]
    if seed.get('description'):
        lines.append(f"- **背景**：{clean(seed['description'], 600)}")
    for rule in seed['rules']:
        lines.append('- **需求依据**：' + _cite(rule))
    for a in seed['anchors']:
        lines += [f"- **代码仓库**：`{a['repository']}`", f"- **种子文件**：`{a['file']}`",
                  f"- **种子函数**：`{a['signature']}`", f"- **代码范围**：第 {a['start']}-{a['end']} 行"]
        if a['root_cause']:
            lines.append(f"- **根因（用户提供）**：{a['root_cause']}")
        v = verdicts.get(str(a['node']))
        if v:
            lines.append(f"- **种子判定（大模型静态复核）**：{verdict_label(v)}。{clean(v['reason'], 600)}")
        if a['source']:
            src = a['source']
            body = src['lines'][:60]
            lines += ['', f"种子源码（只读，第 {src['start']}-{src['start'] + len(body) - 1} 行）：", '',
                      f"```{_lang(a['file'])}", *body, '```']
    counts = {t: sum(c['tier'] == t for c in plan['candidates']) for t in 'ABC'}
    lines += ['', '### 裂变结论', '',
              f"- 裂变候选 {len(plan['candidates'])} 个：A 级 {counts['A']}，B 级 {counts['B']}，C 级 {counts['C']}。"]
    rows = [verdicts.get(str(c['node'])) for c in plan['candidates']]
    done = [v for v in rows if v]
    if done:
        tally = {k: sum(v['verdict'] == k for v in done) for k in VERDICTS}
        independent = [c for c in plan['candidates']
                       if (v := verdicts.get(str(c['node']))) and v['verdict'] == 'CONFIRMED' and v['relation'] == 'INDEPENDENT']
        lines.append(f"- 大模型复核 {len(done)} 个：确认存在 {tally['CONFIRMED']}，疑似 {tally['SUSPECTED']}，"
                     f"不存在 {tally['NOT_BUG']}，证据不足 {tally['INSUFFICIENT']}；其余 {len(rows) - len(done)} 个未复核。")
        if independent:
            lines.append('- 大模型确认的独立缺陷：' + '、'.join(f"{c['key']} `{c['owner']}.{c['method']}`" for c in independent)
                         + '。需按第 4 节证据行人工确认后再提单。')
    else:
        lines.append('- 本次未执行大模型验证，判定列统一为「未复核」，不代表缺陷不存在。')
    lines.append('- 所有判定均为静态分析，未运行业务代码。' +
                 ('已读取同版源码。' if run['mode'] == 'source' else '未指定源码，候选无法核对方法体。'))
    return lines


def _chain_section(plan, limit):
    """Render grouped candidate impact paths."""
    lines = ['', '## 2. 影响链路', '']
    picked = [c for c in plan['candidates'] if c['tier'] in ('A', 'B')]
    if not picked:
        return lines + ['A、B 级没有候选。图谱覆盖不足时不能据此排除同类缺陷。']
    n = 0
    for kind in KINDS:
        rows = [c for c in picked if c['kind'] == kind]
        if not rows:
            continue
        n += 1
        lines += [f'### 2.{n} {kind}（{len(rows)}）', '', IMPACT[kind] if kind != '间接调用方' else '经多层调用使用种子结果。', '']
        for c in rows[:limit]:
            lines.append(f"- {c['key']} `{c['owner']}.{c['method']}`（`{c['file']}`:{c['start']}）：{clean(c['impact'])}")
            if c['route']:
                lines.append(f"  - 关系：{_code(c['route'][:300])}")
        if len(rows) > limit:
            lines.append(f'- 另有 {len(rows) - limit} 项见第 3 节。')
        lines.append('')
    return lines


def _table_section(plan, verdicts, limit):
    """Render the tiered candidate table."""
    lines = ['## 3. 裂变出的候选清单', '',
             '候选来自三图的调用链、同类实现和业务功能关联，是待验证范围，不是已复现的 Bug。'
             '大模型判定分为「确认存在」「疑似」「不存在」「证据不足」；未执行验证时为「未复核」。', '']
    for tier, desc in TIERS.items():
        rows = [c for c in plan['candidates'] if c['tier'] == tier]
        lines += [f'### {tier} 级：{desc}（{len(rows)}）', '']
        if not rows:
            lines += ['无。', '']
            continue
        lines += ['| 优先级 | 文件 | 函数 | 行号 | 裂变依据 | 相关功能 | 大模型判定 |', '|---|---|---|---:|---|---|---|']
        shown = rows if tier != 'C' else rows[:limit]
        for c in shown:
            basis = c['kind'] + (f"（{c['depth']} 层）" if c['kind'] == '间接调用方' else '')
            if c.get('tier_reason'):
                basis += '：' + c['tier_reason']
            lines.append(f"| {c['key']} | `{_cell(c['file'])}` | `{_cell(c['owner'] + '.' if c['owner'] else '')}{_cell(c['method'])}()` "
                         f"| {c['start']} | {_cell(basis)} | {_cell(c['feature'])} | {verdict_label(verdicts.get(str(c['node'])))} |")
        if len(rows) > len(shown):
            lines.append(f'\nC 级另有 {len(rows) - len(shown)} 项未展开，详见 `plan.json`。')
        lines.append('')
    return lines


def _verify_section(plan, verdicts):
    """Render model verdicts and their evidence."""
    lines = ['## 4. 大模型验证结果', '']
    info = plan['llm'].get('verify')
    if not verdicts:
        return lines + ['本次未执行。运行第二步 `verify.py` 后，此节列出逐项判定、证据行和复测建议。', '']
    if info:
        lines += [f"模型 `{info['model']}`，复核 {info['checked']} 项（层级 {'、'.join(info['tiers'])}），"
                  f"请求 {info['calls']} 次，缓存命中 {info['cached']} 次，失败 {info['failed']} 项。"
                  '判定依据为本次提供的源码行和需求原文，是静态审查结论，不等于运行复现。', '']
    by_node = {str(c['node']): c for c in plan['candidates']}
    seeds = {str(a['node']): a for a in plan['seed']['anchors']}
    for node, v in verdicts.items():
        target = by_node.get(node) or seeds.get(node)
        if not target:
            continue
        key = target.get('key', '种子')
        name = f"{target.get('owner') + '.' if target.get('owner') else ''}{target['method']}"
        lines += [f"### {key} `{name}` — {verdict_label(v)}", '', f"- 理由：{clean(v['reason'], 1200)}"]
        if v.get('evidence_lines'):
            lines.append(f"- 证据行：`{target['file']}` L{', L'.join(map(str, v['evidence_lines']))}")
        for field, label in (('symptom', '可能表现'), ('fix', '修复建议'), ('note', '校验说明')):
            if v.get(field):
                lines.append(f'- {label}：{clean(v[field], 800)}')
        if t := v.get('test'):
            lines.append(f"- 复测：输入 {_code(_fmt(t.get('input', '')))}；预期 {_code(_fmt(t.get('expected', '')))}；"
                         f"对照 {_code(_fmt(t.get('control', '')))}")
        lines.append('')
    return lines


def _fix_section(plan, verdicts):
    """Render seed repair guidance and independent defects."""
    seed = plan['seed']
    lines = ['## 5. 建议的 RD 修复方案', '', '### 5.1 先修种子根因', '']
    for a in seed['anchors']:
        v = verdicts.get(str(a['node'])) or {}
        lines.append(f"- 位置：`{a['file']}`:{a['start']}-{a['end']} `{a['signature']}`")
        if a['root_cause']:
            lines.append(f"- 根因：{a['root_cause']}")
        lines.append('- 修复：' + clean(v.get('fix') or seed['advice']))
    lines.append('- 只在根因处修改一次，不在调用方补偿。')
    independent = [(c, v) for c in plan['candidates']
                   if (v := verdicts.get(str(c['node']))) and v['relation'] == 'INDEPENDENT'
                   and v['verdict'] in ('CONFIRMED', 'SUSPECTED')]
    lines += ['', '### 5.2 独立缺陷（需单独修复）', '']
    if independent:
        for c, v in independent:
            lines.append(f"- {c['key']} `{c['owner']}.{c['method']}`（{verdict_label(v)}）：{clean(v.get('fix') or v['reason'], 400)}")
    else:
        lines.append('- 暂无。' + ('' if verdicts else '需第二步验证后判断。'))
    regress = [c for c in plan['candidates'] if c['tier'] == 'A' and c['kind'] == '直接调用方']
    regress += [c for c in plan['candidates'] if (v := verdicts.get(str(c['node']))) and v['relation'] == 'PROPAGATED'
                and c not in regress]
    lines += ['', '### 5.3 修复后必须同步回归', '']
    if regress:
        lines += [f"{n}. {c['key']} `{c['owner']}.{c['method']}`（`{c['file']}`:{c['start']}）：确认随种子修复恢复，不另提缺陷。"
                  for n, c in enumerate(regress, 1)]
    else:
        lines.append('- 无直接调用方。')
    lines.append(f"{len(regress) + 1}. 其他同组标签或分支的原有行为不变。")
    return lines


def _test_section(plan, verdicts):
    """Render suggested regression checks."""
    seed = plan['seed']
    lines = ['', '## 6. 推荐验证用例', '', f"### {seed['bug_id']}-T1：种子完整性", '',
             f"- 入口：`{seed['anchors'][0]['signature']}`" if seed['anchors'] else '- 入口：待确认',
             f"- 预期：{_code(_fmt(seed['expected']))}", f"- 当前错误结果：{_code(_fmt(seed['actual']))}",
             '- 对照：只改变触发条件的正常输入，确认输出不变。']
    if seed['paired_checks']:
        lines += ['', '需求推断的接口复测（不是源码枚举值或已执行结果）：', *seed['paired_checks']]
    n = 1
    for c in plan['candidates']:
        v = verdicts.get(str(c['node']))
        if not v or not v.get('test') or v['verdict'] not in ('CONFIRMED', 'SUSPECTED'):
            continue
        n += 1
        t = v['test']
        lines += ['', f"### {seed['bug_id']}-T{n}：{c['key']} `{c['owner']}.{c['method']}`", '',
                  f"- 输入：{_code(_fmt(t.get('input', '')))}", f"- 预期：{_code(_fmt(t.get('expected', '')))}",
                  f"- 对照：{_code(_fmt(t.get('control', '')))}"]
    return lines


def _run_section(plan):
    """Render analysis mode, counts and limitations."""
    run, llm = plan['run'], plan['llm']
    lines = ['', '## 7. 运行说明与限制', '',
             f"- 策略 `{run['strategy']}`，静态核对 `{run['verify']}`，"
             + ('源码增强（只读）' if run['mode'] == 'source' else '纯三图（未读取源码）') + '。',
             f"- 召回 {run['recalled']} 个方法，主排序入选 {run['shortlist']} 个；分组 "
             + '，'.join(f'{k} {v}' for k, v in run['groups'].items()) + f"；内存补充待审关系 {run['added_relations']} 条。",
             '- A/B/C 由规则分级：直接调用方与同类同名族实现为 A；业务功能关联、间接调用和下游依赖为 B；'
             '名称或结构相似、共用依赖、待审调用、测试方法为 C。']
    if llm.get('annotate'):
        info = llm['annotate']
        lines.append(f"- 第一步大模型 `{info['model']}` 补写了相关功能与可能表现，调整分级 {info['retiered']} 项"
                     f"（原规则分级保留在 plan.json 的 tier_rule）。")
    else:
        lines.append('- 第一步未使用大模型，相关功能取自需求原文或关系类型。')
    lines += ['- 未执行业务代码、动态测试或修复实验；大模型判定是静态审查，需人工或运行时确认。']
    lines += [f'- 注意：{clean(note, 400)}' for note in run['notes']]
    return lines


def render(plan, verdicts=None, *, limit=10):
    """Render a structured fission plan as a Markdown report."""
    verdicts = verdicts or {}
    seed = plan['seed']
    lines = [f"# BUG裂变方案：{clean(seed['title'])}", '',
             *_seed_section(plan, verdicts), '', '---', *_chain_section(plan, limit), '---', '',
             *_table_section(plan, verdicts, limit), '---', '', *_verify_section(plan, verdicts), '---', '',
             *_fix_section(plan, verdicts), *_test_section(plan, verdicts), *_run_section(plan)]
    return '\n'.join(lines) + '\n'
