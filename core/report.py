"""One bug seed + three existing graphs -> one local RD plan."""
from collections import Counter
import json
import re

from . import dedup
from .business_relations import _MAPPING
from .inputs import pending
from .leads import from_path
from .models import UNKNOWN


def inline(value, limit=400):
    if not isinstance(value, str):
        value = json.dumps(value, ensure_ascii=False)
    value = re.sub(r'(?i)(\b(?:password|api[_-]?key|token|secret|authorization)\b["\s]*[:=]\s*)'
                   r'("[^"]*"|(?:Bearer\s+)?[^\s,;]+)', r'\1[已隐藏]', value)
    value = ' '.join(value.split()).replace('`', 'ˋ')
    return '`' + value[:limit] + ('…' if len(value) > limit else '') + '`'


def position(g, i):
    m = g.methods[i]
    return f"#{i} {inline(m['name'])} {inline(m['path'])}:{m['start_line']}-{m['end_line']}"

def advice(seed):
    expected, actual = seed['expected_behavior'], seed['actual_behavior']
    if isinstance(actual, dict) and actual.get('missing_labels'):
        return (f"逐项核对 {inline(actual['missing_labels'])} 的声明、分组映射和返回过滤。"
                '在首次丢失处补齐映射，校验顺序、重复项和其他分组不变。')
    if isinstance(expected, bool) or isinstance(actual, bool):
        return '分别跟踪显式 true、false 和未传值的分支，仅在契约允许的缺省分支应用默认值。'
    if isinstance(expected, list):
        return '对比过滤、去重和排序前后的集合差异，修正首次产生缺项、多项或错序的步骤。'
    if type(expected) in (float, int):
        return '逐步比对输入、单位、边界判断和计算结果，修正首次偏离的表达式，并覆盖相邻边界值。'
    return '沿输入解析、业务判断和结果转换记录中间值，在首次偏离预期的分支修正，避免在调用方重复补偿。'


def check_point(reasons, seed):
    if '共享字段' in reasons:
        return '比较同一字段在传入、缺省和回填时的取值，检查是否被覆盖。'
    if '覆写方法' in reasons:
        return '用同一合法输入分别调用基础实现和覆写实现，检查子类是否遵守接口约定。'
    if '同一契约' in reasons:
        return '将种子输入送到另一个实现；确认前置条件相同后，对比两处输出和需求断言。'
    actual = seed['actual_behavior']
    if isinstance(actual, dict) and actual.get('missing_labels'):
        return '按目标分组独立列出应有子项，与实际返回做双向差集；检查是否另有遗漏或串组。'
    if '结构指纹相同' in reasons:
        return '比较结构相同的条件分支，检查目标是否也走到产生偏差的分支。'
    return '单独调用该入口，构造等价触发条件和正常对照，按其自身规则断言输出。'


def paired_checks(g, seed, docs):
    actual = seed['actual_behavior']
    labels = actual.get('missing_labels') if isinstance(actual, dict) else None
    if not isinstance(labels, list):
        return []
    result, seen = [], set()
    for d in docs:
        p = g.nodes[d]['properties']
        text = p.get('evidence') or g.docs[d]
        entries = [(code, name.strip()) for code, name in _MAPPING.findall(text)]
        for index, (code, name) in enumerate(entries):
            key = (p.get('path'), p.get('start_line'), name, code)
            if name not in labels or key in seen:
                continue
            seen.add(key)
            others = entries[max(0, index - 1):index] + entries[index + 1:index + 2]
            controls = '、'.join(inline(f'{v}:{label}') for v, label in others if label != name)
            line = (f"- PRD #{g.doc_ids[d]}：先确认适用范围，再固定该渠道与策略，仅将模拟命中项切到 "
                    f"{inline(name)}，核对输出编号 {inline(code)}，检查无重复、无串组。")
            if controls:
                line += ' 相邻对照（先核实同组）：' + controls + '。'
            result.append(line)
    return result


def quote_key(g, d):
    p = g.nodes[d]['properties']
    return (p.get('path'), p.get('start_line'), p.get('evidence') or p.get('source_text') or p.get('name'))


def citation(g, d):
    p = g.nodes[d]['properties']
    text = quote_key(g, d)[2]
    return (f"PRD #{g.doc_ids[d]}（融合 #{d}）{inline(p.get('path', '?'))}:{p.get('start_line', '?')} "
            f"{inline(text, 240)}" + ('（待审）' if pending(p) else ''))


def trace(route):
    parts = [f'#{route.nodes[0]}']
    for kind, i in zip(route.kinds, route.nodes[1:], strict=True):
        if kind.startswith('~') or kind in {'AST_FINGERPRINT', 'NAME_SIMILARITY'}:
            arrow = '~' + kind.lstrip('~') + '~'
        else:
            arrow = '←' + kind[1:] if kind.startswith('<') else kind + '→'
        parts.append(f'{arrow} #{i}')
    return inline(' '.join(parts), 800) + ('（待审）' if route.pending else '')


def static_lines(row):
    if not row.static_record:
        return []
    data = row.static_record.static_analysis
    lines = [f'   - 静态核对：{row.static_record.conclusion.value}；当前 {row.evidence_level.value} · {row.verification_status.value} · {row.classification.value}']
    for finding in data['findings']:
        at = f"，源码 L{finding['line']}" if finding['line'] else ''
        lines.append(f"   - 融合 #{finding['doc']} {inline(finding['prd_path'] or '?')}:{finding['prd_line'] or '?'}"
                     f"{at} · {finding['level']} · 范围 {inline(finding['scope'], 80)}："
                     f"{inline(finding['expected'], 160)} "
                     f"{finding['conclusion']}，{inline(finding['difference'])}。")
        if 'actual' in finding:
            lines.append(f"   - 局部判断：{inline(finding['actual'], 180)}；建议触发：{inline(finding['trigger'])}；"
                         f"正常对照建议：{inline(finding['control'])}（静态推导）。")
        checks = []
        for check in finding['checks']:
            if check['status'] in ('POSSIBLE', 'CONFIRMED'):
                pos = f" #{check['node']} L{check['lines']}" if check['lines'] else ''
                checks.append(f"{check['direction']} {check['status']}{pos}：{check['reason']}")
        for status in ('NOT_FOUND', 'UNKNOWN'):
            directions = [c['direction'] for c in finding['checks'] if c['status'] == status]
            if directions:
                checks.append(status + '：' + '、'.join(directions))
        lines.append('   - 反证：' + '；'.join(checks))
    if data['differences']:
        kinds = dict.fromkeys(d['kind'] for d in data['differences'])
        lines.append('   - 与种子实现差异（仅线索）：' + '、'.join(kinds))
    if data['gaps']:
        lines.append('   - 待核实：' + inline('；'.join(data['gaps']), 400))
    return lines


def static_summary(groups):
    rows = [r for items in groups.values() for _, _, r in items if r.static_record]
    if not rows:
        return []
    counts = Counter(r.static_record.conclusion.value for r in rows)
    levels = Counter(min(r.evidence_level.value, 'E2') for r in rows)
    deviations = sum(any(f['conclusion'] == 'INCONSISTENT' for f in r.static_record.static_analysis['findings'])
                     for r in rows)
    return ['', '**静态验证概览（全部分组候选）**：' + '；'.join(f'{k} {levels[k]}' for k in ('E0', 'E1', 'E2')),
            f"已静态核对 {counts['STATIC_CHECKED']}，其中明确静态偏差 {deviations}；"
            f"受阻 {counts['BLOCKED']}；已排除 {counts['REJECTED']}。静态分析不等于运行复现，不计作已确认 Bug。",
            '反证 NOT_FOUND 仅表示已查范围未发现，UNKNOWN 表示材料不足。']


def fusion_lines(row):
    parts = row.score_components
    items = [f"{key} {value:.2f}×{parts['weights'][key]:.3f}={parts['weighted'][key]:.3f}"
             for key, value in parts['raw'].items()]
    info = row.fusion
    lines = [f"   - 融合排序：{row.score:.6f}（{'；'.join(items)}）；降权：{'、'.join(parts['penalties']) or '无'}。",
             '   - 召回通道：' + '、'.join(row.recall_channels) + '；独立依据：' + ('、'.join(parts['families']) or '暂无')]
    conditions = []
    for paths in row.graph_paths.values():
        for path in paths:
            for step in path['steps']:
                for key in ('precondition', 'condition', 'scope'):
                    if key in step:
                        conditions.append(f"边 #{step['edge_index']} {key}={inline(step[key], 100)}")
    if conditions:
        lines.append('   - 适用前提：' + '；'.join(list(dict.fromkeys(conditions))[:4]))
    if info['cross_from']:
        lines.append(f"   - F7 跨仓：{inline(row.repository)}，版本 {inline(info['snapshot'] or '待核实')}。")
    if row.trigger_condition is not UNKNOWN:
        lines.append('   - 触发条件：' + inline(row.trigger_condition))
    if row.call_chain_regression:
        lines.append('   - 同时纳入调用链回归：' + '、'.join(info['calls']) +
                     ('；另有独立核查依据。' if info['independent'] else '；先核实是否仅随种子受影响。'))
    for obs in info['observations'][:2]:
        lines.append(f"   - 源码补查（非图边）L{obs['lines']}：{inline(obs['signals'], 240)}")
    return lines


def session_lines(session):
    mode, turns = session['mode'], session['rounds']
    methods = session['methods']
    def label(key):
        return f'#{methods[key]}:{key[:8]}' if key in methods else '原种子'

    roots = session['roots']
    shared = [r for r in roots if r['attribution_status'] == 'POSSIBLE_SHARED']
    lines = ['', '**裂变追踪**',
             f"- 模式 {mode}，实际分析 {len(turns)} 轮，正式轮次 {session['formal_rounds']}。"
             '静态探索不计入正式裂变或真实发现率。',
             f"- 候选预算 {session['used']}/{session['limits']['max_total_candidates']}，每轮主排序上限 {session['top_m']}，"
             f"下一轮起点上限 {session['limits']['max_children']}；停止原因 {session['stop']}。",
             f"- 重复命中 {session['duplicate_hits']} 次（含回环），按跨轮标识去重后重复列项 "
             f"{session['duplicate_entries']}。",
             f"- 根因分组 {session['root_groups']}（含未决），疑似共享根因 {len(shared)}，"
             f"已确认独立根因 {session['confirmed_independent']}，"
             f"已确认新增 Bug {session['confirmed_bugs']}。候选数量 ≠ 根因数量 ≠ 已确认 Bug 数量。"]
    for turn in turns:
        lines.append(f"- 第 {turn['number']} 轮：新增 {len(turn['new'])}，重复命中 {len(turn['duplicates'])}，"
                     f"主排序 {turn['selected']}，排除 {len(turn['excluded'])}，剩余 {turn['remaining']}；截断 {inline(turn['clipped'])}。")
        links = [f'{label(p)} → {label(c)} ({kind})' for p, c, kind in turn['links']]
        if links:
            lines.append('  父子关系：' + inline('；'.join(links), 2000))
    for root in shared:
        lines.append(f"- 疑似共享位置 {inline(root['fix_point'])}，影响入口 {inline(root['affected_entries'])}，"
                     f"条件 {inline(root['error_condition'])}；{root['attribution_reason']}。")
    return lines


def fusion_summary(stats, session=None):
    hits = stats['hits']
    raw = sum(n for k, n in hits.items() if k != 'F7')
    return ['', '**裂变策略概览（fusion）**' if session else '**裂变策略概览（fusion，单轮）**',
            f"- 原始命中 {raw}（不含 F7 标记），合并后 {stats['unique']}，主排序入选 {stats['selected']}，"
            f"覆盖功能/独立条款 {stats['features']}。",
            '- 七维：' + inline(stats['dimensions']), '- 各通道：' + inline(hits, 1200),
            f"- 回归范围 {stats['regression']}，与同类候选交叉的方法编号 {inline(stats['overlap'])}（不重复列项）。",
            f"- 静态验证记录 {stats['verified_static']}，已排除 {stats['excluded']}。各口径不能相加。",
            f"- 遍历截断节点 {stats['clipped_nodes']}；截断明细 {inline(stats['clipped'])}。"
            '限额外候选未全面核对；分数是初始排序权重，不代表缺陷概率。']


def candidate(g, seed, group, index, row):
    i, reasons, result = row
    lines = [f'{index}. {position(g, i)}']
    if result.discovery is not UNKNOWN:
        info = result.discovery
        lines.append(f"   - 主动发现 {info['grade']} · {','.join(info['strategies'])}，功能/条款 {inline(result.fusion['features'])}。")
        lines.extend(f"   - L{n['line']}：{inline(n['reason'])}" for n in info['notes'][:5])
        if info['peers']:
            lines.append('   - 平行实现（仅比较）：' + inline(info['peers']))
        for case in info['cases']:
            lines.append('   - 验收：' + inline(case) + ('' if case['covered'] else '；未见测试映射，需补覆盖'))
    elif result.cross_id is not UNKNOWN:
        source = '静态探索' if (result.round > 1 or not seed) and result.fusion.get('exploratory') else '种子关联'
        lines.append(f'   - {source}：第 {result.round} 轮，标识 {result.cross_id[:8]}，'
                     f'父来源 {inline([p[:8] for p in result.parent_ids])}。')
    paths = {}
    for reason, route in reasons.items():
        paths.setdefault(trace(route), reason)
    if paths and result.discovery is UNKNOWN:
        lines.append('   - 依据：' + '；'.join(f'{label} {path}' for path, label in list(paths.items())[:3 if result.static_record else None]))
    contexts = result.business_context
    if result.fusion is not UNKNOWN and result.score_components is not UNKNOWN:
        lines.extend(fusion_lines(result))
    elif result.score is not UNKNOWN:
        scores = '，'.join(f'{k}={v:.3f}' for k, v in result.get('score_components', {}).items())
        lines.append(f"   - 排序：{result.score:.4f}（{scores or '文本扩展'}）")
        if comparison := result.get('write_comparison'):
            lines.append(f"   - 布尔赋值对照：{inline(comparison['kind'])}，证据行 {inline(comparison['lines'])}。")
    docs = [c['rule']['id'] for c in contexts]
    if result.fusion is UNKNOWN:
        docs += [r.nodes[-2] for r in reasons.values() if len(r.nodes) > 1 and r.nodes[-2] in g.docs]
        docs += sorted(g.rules.get(i, ()))
    if docs:
        lines.append('   - 目标规则（需核实）：' + citation(g, docs[0]))
    elif group == '同类缺陷候选':
        lines.append('   - 缺少目标规则。先核对该方法负责的层级、版本与适用范围，不照搬种子预期。')
    if '测试覆盖' in reasons:
        action = '测试入口仅作覆盖线索，核对已有断言和缺失用例，不作为业务实现缺陷。'
    elif not seed:
        action = '按目标条款固定适用条件，核对失败输入和仅改变一个变量的对照。'
    elif group == '同类缺陷候选':
        action = check_point(reasons, seed)
    elif '上游调用' in reasons:
        action = '从该入口复测，比较调用前后的值。若随种子修复恢复，不另提缺陷。'
    elif '下游依赖' in reasons:
        action = '记录接收的参数和返回值，区分调用方传值错误与下游返回偏差。'
    else:
        action = '仅在确认相同前提且有独立需求依据后扩大排查。'
    lines.append('   - 验证：' + action)
    lines.extend(static_lines(result))
    lines.extend(dynamic_lines(result))
    return lines


def dynamic_lines(row):
    lines = []
    for record in row.verification_history:
        if record.verification_type != 'dynamic':
            continue
        obs = record.observation
        lines.append(f'   - 动态第 {record.round} 轮：{record.conclusion.value}' +
                     ('；' + inline(record.blocked_reason) if record.blocked_reason else ''))
        if record.test_input is not UNKNOWN:
            lines.append(f'     输入 {inline(record.test_input)}，预期 {inline(record.expected_result)}，对照 {inline(record.control)}。')
        if record.actual_result is not UNKNOWN:
            source = '真实执行' if record.evidence[0].confirmed else '模拟/离线或版本未核实'
            lines.append(f"     {source}：观测 {inline(record.actual_result)}，来源 {inline(obs['source'])}，"
                         f"环境 {inline(obs['environment'])}，版本 {inline(obs.get('version'))}，{obs['duration_ms']} ms。")
    return lines


def conclusions(rows, roots, verify):
    return dict(verify=verify, candidates=len(rows), root_groups=len(roots),
                confirmed_bugs=sum(root.independent_fix is True for root in roots),
                deviations=sum(bool(dedup.deviations(r)) and r.classification.value == 'LEAD' for r in rows),
                leads=sum(r.classification.value == 'LEAD' for r in rows),
                excluded=sum(r.classification.value == 'CONTROL' for r in rows),
                regression=sum(bool(r.call_chain_regression) or r.classification.value == 'IMPACT' for r in rows))


def overview(g, ranked):
    c = ranked['conclusions']
    area = ranked.get('discovery')
    mode = '主动发现' if area else '已知 Bug 裂变'
    lines = ['', '## 1. 分析结论', '',
             f"**已确认独立 Bug {c['confirmed_bugs']}**。候选 {c['candidates']}，根因组 {c['root_groups']}（含未决）。",
             f"- {mode} · {c['verify']} · {'源码增强（只读）' if g.source_root else '纯三图，未指定源码'}。",
             f"- 待确认线索 {c['leads']}（其中明确静态偏差 {c['deviations']}），已排除 {c['excluded']}，回归范围 {c['regression']}（可交叉）。"]
    if area:
        lines += ['', '## 2. 主动发现概览', '', f"- 范围 {inline(area['scope'])}；策略 {inline(area['strategies'])}。",
                  f"- 初始发现 {area['findings']}，分级 {inline(area['grades'])}。D 含无方法的需求缺口，不计入缺陷。"]
        lines.extend(f"- D：{citation(g, item['doc'])}，{item['reason']}。" for item in area['gaps'])
    return lines


def findings(g, seed, ranked, groups, limit, fixes):
    items = [(name, item) for name, rows in groups.items() for item in rows]
    roots = {k: root for root in ranked['roots'] for k in root.affected_candidates}
    categories = {k: [] for k in ('已确认独立缺陷', '高价值待确认线索及其他线索', '同根因影响及调用链回归', '已排除候选')}
    confirmed, leads, impacts, excluded = categories.values()
    seen = set()
    for name, item in items:
        i, reasons, row = item
        root = roots.get(row.get('cross_id', row.candidate_id))
        if row.classification.value == 'CONTROL':
            excluded.append((name, item))
        elif dedup.confirmed(row) and root.root_cause_id not in seen:
            seen.add(root.root_cause_id)
            confirmed.append((name, item))
        elif row.classification.value in ('IMPACT', 'BUG') or name == '调用链回归':
            impacts.append((name, item))
        else:
            leads.append((name, item))
    leads.sort(key=lambda item: not bool(dedup.deviations(item[1][2])))
    lines = []
    for n, (title, section) in enumerate(categories.items(), 3):
        lines += ['', f'## {n}. {title}（展示 {min(limit, len(section))}/{len(section)}）', '']
        if n == 5:
            overlap = [r.code_node_id for _, (_, _, r) in leads + confirmed if r.call_chain_regression]
            if overlap:
                lines.append('同列为回归的入口（见上文）：' + inline(overlap))
        for index, (name, item) in enumerate(section[:limit], 1):
            i, _, row = item
            root = roots.get(row.get('cross_id', row.candidate_id))
            if root and root.independent_fix is not None:
                ref = root.root_cause_id[:10]
                if n == 5 and root.root_cause_id in seen:
                    lines.append(f'{index}. #{i} 见根因 {ref}，纳入同修复点复测。')
                    continue
                seen.add(root.root_cause_id)
                lines.append(f'根因 {ref}：{inline(root.root_cause)}；修复点 {inline(root.fix_point)}；{inline(root.attribution_reason)}。')
            lines.extend(candidate(g, seed, name, index, item))
    lines += ['', '## 7. RD 修复及复测建议', '', '优先复核已确认修复点，再核对 E2 偏差。仅修正首个偏离契约的位置；覆盖边界两侧、失败输入和单变量正常对照。', *fixes,
              '', '## 8. 覆盖范围及限制', '', f'每节最多展开 {limit} 项；未覆盖、受阻或无候选不代表没有问题。']
    if area := ranked.get('discovery'):
        lines.append(f"方法 {area['methods']}，条款 {area['rules']}，核对假设 {area['checked']}，裂变起点 {area['seeds']}；预算 {inline(area['limits'])}，截断 {inline(area['clipped'])}，遍历 {inline(area['traversal'])}，停止 {area['stop']}。")
    if runtime := ranked.get('dynamic'):
        lines.append(f"适配器 {inline(runtime['adapter'])}，候选 {runtime['used']}/{runtime['maximum']}，每个 {runtime['rounds']} 轮，尝试 {runtime['attempts']} 次，截断 {runtime['clipped']}。原因 {inline(runtime['reasons'])}。")
    if 'fission' in ranked:
        lines.extend(session_lines(ranked['fission']))
    if ranked.get('fusion', {}).get('hits') is not None:
        lines.extend(fusion_summary(ranked['fusion'], ranked.get('fission')))
    return lines


def report(g, seed, loc, profile, hints, ranked, groups, added, limit):
    modern = 'conclusions' in ranked
    if 'discovery' in ranked:
        lines = ['# BUG裂变方案：主动发现', *overview(g, ranked), *static_summary(groups)]
        lines.extend('- 注意：' + note for note in g.notes)
        lines.extend(findings(g, seed, ranked, groups, limit, []))
        return '\n'.join(lines) + '\n'
    anchors = profile['anchors']
    mode = '源码增强（只读）' if g.source_root else '纯三图（未读取源码，无法确认方法体）'
    status = '用户指定位置' if seed.get('confirmed_anchors') else '文本定位假设，需确认入口'
    counts = '；'.join(f'{k} {len(v)} 项' for k, v in groups.items())
    lines = [f"# BUG裂变方案：{inline(seed['title'])}", '',
             f'**{status if anchors else "未定位，暂缓扩展"}**。{counts}。', '',
             f'> {mode}。未执行测试；候选未复现。分数仅用于排序，~…~ 表示推断。', '',
             '## 1. 缺陷画像与定位', '', f"- 预期：{inline(profile['business_invariant'], 1200)}",
             f"- 实际：{inline(seed['actual_behavior'], 1200)}"]
    if modern:
        notice = '动态观测见各候选；受阻不代表复现。' if 'dynamic' in ranked else '未执行测试；候选未复现。'
        lines = [lines[0], *overview(g, ranked), '', '## 2. 原始缺陷与定位', '', lines[2], notice, *lines[-2:]]
    fixes = []
    for key, label in [('description', '背景'), ('input_data', '触发输入'), ('repro_steps', '复现步骤')]:
        if key in seed:
            lines.append(f'- {label}：{inline(seed[key], 800)}')
    lines.extend('- 注意：' + note for note in g.notes)
    if not modern and 'fission' in ranked:
        lines.extend(session_lines(ranked['fission']))
    if not anchors:
        if modern:
            lines.extend(findings(g, seed, ranked, groups, limit, ['先确认原始业务入口，再扩大排查。']))
        return '\n'.join(lines) + '\n'
    for r in loc['roots']:
        lines.append('- 入口：' + position(g, r['code_node_id']))
        if r['evidence_lines']:
            lines.append(f"  - 已匹配源码行：{inline(r['evidence_lines'][:20])}")
    if profile['code_mechanism']:
        lines.append('- 用户提供的根因信息：' + inline(profile['code_mechanism']))
    lines += ['- 排查假设：' + profile['hypothesis'], '', '## 2. 修复与配对复测', '',
              '1. 固定版本、策略和触发输入，记录首次不符合预期的位置。', '2. ' + advice(seed),
              '3. 复用相同输入断言预期；另选只改变触发条件的正常输入，确认正常输出不变。',
              '4. 隔离种子影响，只有目标仍独立违反自身规则时才单独提报。']
    mapped = [m['rule']['id'] for m in loc['feature_mapping']]
    checks = paired_checks(g, seed, mapped + hints)
    if checks:
        lines += ['', '以下为需求推断的接口复测建议，不是源码枚举值或已执行结果：', *checks]
    if modern:
        start = lines.index('## 2. 修复与配对复测')
        fixes, lines = lines[start+1:], lines[:start]
    lines += ['', '## 3. 业务功能反查与扩展', '', f'本次在内存补充 {added} 条待审关系，未改写输入。']
    if modern:
        lines[-3] = '**业务功能反查与扩展**'
    for m in loc['feature_mapping']:
        lines.append(f"- {inline(m['feature']['name'])}（{m['kind']}）：{trace(from_path(g, m['path']))}")
        lines.append('  - ' + citation(g, m['rule']['id']))
    for i in loc['unmapped_anchors']:
        lines.append(f'- #{i} 缺少功能映射，需核实业务范围。')
    quoted = {quote_key(g, d) for d in mapped}
    for d in hints:
        if quote_key(g, d) not in quoted:
            lines.append('- 文本推断，非实现关系：' + citation(g, d))
    seen = set()
    for r in ranked['feature_routes']:
        if r['relation'] == 'SAME_FEATURE':
            continue
        edges = tuple(x['edge_index'] for x in r.get('business_evidence', []))
        endpoints = (r['path']['nodes'][0], r['relation'], edges or tuple(r['path']['nodes']))
        if r['relation'] in {'PARALLEL_WITH', 'SIMILAR_TO', 'SHARES_RULE'} and endpoints in seen:
            continue
        seen.add(endpoints)
        lines.append(f"- {r['relation']} 至 {inline(r['feature']['name'])}：{trace(from_path(g, r['path']))}")
        for detail in r.get('business_evidence', []):
            for diff in detail['differences'] or []:
                lines.append('  - 差异：' + inline(diff))
            for ev in detail['evidence'][:2]:
                lines.append(f"  - {inline(ev.get('document_id'))}:{ev.get('line')} {inline(ev.get('text'), 160)}")
    if 'fusion' in ranked:
        if not modern:
            lines.extend(fusion_summary(ranked['fusion'], ranked.get('fission')))
    else:
        lines += ['', f"主排序召回 {ranked['unique_recalled']} 个方法，入选 {len(ranked['candidates'])} 个。"
                  '下列分组另保留图谱补充线索并按方法去重，调用关系优先列入回归。']
    if 'text_recalled' in ranked:
        lines.append(f"文本扩展额外检索 {ranked['text_recalled']} 个方法（可能重叠，单独计分）。")
    if not any(groups.values()):
        lines.append('未召回其他方法。图谱覆盖不足以排除同类缺陷。')
    lines.extend(static_summary(groups))
    if modern:
        lines.extend(findings(g, seed, ranked, groups, limit, fixes))
        return '\n'.join(lines) + '\n'
    for n, (name, rows) in enumerate(groups.items(), 4):
        lines += ['', f'## {n}. {name}（展示 {min(limit, len(rows))}/{len(rows)}）', '']
        for index, row in enumerate(rows[:limit], 1):
            lines.extend(candidate(g, seed, name, index, row))
    return '\n'.join(lines) + '\n'


