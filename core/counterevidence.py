"""Bounded counterchecks. A caller guard is evidence about one path only."""
from enum import StrEnum
import re

from .rule_validation import Conclusion


class CounterStatus(StrEnum):
    CONFIRMED = 'CONFIRMED'
    POSSIBLE = 'POSSIBLE'
    NOT_FOUND = 'NOT_FOUND'
    UNKNOWN = 'UNKNOWN'


def inspect(source, rule, result, text, callers, parallel, *, grounded=False):
    checks = []

    def note(direction, status, reason, lines=(), node=None):
        checks.append(dict(direction=direction, status=status, reason=reason,
                           node=source.node if node is None else node, lines=list(lines)))

    unknown, possible = CounterStatus.UNKNOWN, CounterStatus.POSSIBLE
    local = unknown if source.gap else CounterStatus.NOT_FOUND
    excluded = result['conclusion'] == Conclusion.NOT_APPLICABLE and grounded
    note('适用性', CounterStatus.CONFIRMED if excluded else CounterStatus.NOT_FOUND if grounded else unknown,
         '条款明确排除当前方法' if excluded else '仅核对目标直边和条款范围' if grounded else '缺少适用依据')

    field = rule.get('field') if rule else None
    for caller in callers:
        if caller is None:
            continue
        for guard in caller.of('if'):
            if not field or field not in guard['fields'] or not guard['action'].startswith(('return', 'throw')):
                continue
            calls = [c for c in caller.of('call') if c['target'].split('.')[-1] == source.name
                     and field in c['fields'] and c['line'] > guard['line']]
            if calls:
                note('前置条件', possible, '调用前存在同字段退出判断，需核实参数映射及其他入口',
                     (guard['line'], calls[0]['line']), caller.node)
                break
        else:
            continue
        break
    else:
        inspected = bool(callers and field and all(callers))
        note('前置条件', CounterStatus.NOT_FOUND if inspected else unknown,
             '所查直接调用方未见同字段退出判断' if inspected else '调用方、版本或输入可达性未知')

    writes = source.of('write')
    if grounded and result.get('corrected'):
        note('下游纠正', CounterStatus.CONFIRMED, '同一局部变量无条件恢复为原输入，随后直接返回',
             [f['line'] for f in writes + source.of('return')])
    elif len(writes) > 1 or any(f['target'].endswith('filter') for f in source.of('collection')):
        note('下游纠正', possible, '有后续写入或过滤，核实最终输出', [f['line'] for f in writes])
    else:
        note('下游纠正', local, '仅检查方法内写入，跨方法修正未知')

    defaults = source.of('ternary') + [w for w in writes if 'new ' in w['expression']]
    note('默认值', possible if defaults and not (grounded and rule and rule['kind'] == 'default') else local,
         '检查初始化及空值回退分支' if defaults else '仅检查局部初始化与回退', [f['line'] for f in defaults])
    config = re.search(r'config|featureFlag|settings|toggle|switchOn|@Value', source.body, re.I)
    note('配置开关', possible if config else unknown, '存在配置引用，值待核实' if config else '无实际配置快照')
    exception = re.search('例外|除外|豁免|仅适用|特殊|但允许|不适用', text)
    note('合法例外', CounterStatus.CONFIRMED if excluded else possible if exception else
         CounterStatus.NOT_FOUND if text else unknown, '条款含范围限制' if exception else '仅检查当前引文')
    note('平行实现', possible if parallel else unknown,
         '种子与目标引文不同，不传播种子约束' if parallel else '无法据此证明契约相同')
    return checks
