"""Small, closed PRD grammars and matching Java method shapes. No code execution."""
from enum import StrEnum
from functools import lru_cache
import re

from .source_analysis import NAME


class Conclusion(StrEnum):
    CONSISTENT = 'CONSISTENT'
    INCONSISTENT = 'INCONSISTENT'
    POSSIBLE = 'POSSIBLE_INCONSISTENCY'
    INSUFFICIENT = 'INSUFFICIENT_EVIDENCE'
    NOT_APPLICABLE = 'NOT_APPLICABLE'


def parse(text):
    result = _parse(text)
    return result.copy() if result else None


@lru_cache(maxsize=4096)
def _parse(text):
    clause = text.strip().rstrip('。').replace('`', '')
    patterns = {
        'limit': rf'(?:({NAME})\s*)?(?:最多(?:允许)?|不得超过|不超过|至少|不少于)\s*(\d{{1,9}})\s*(?:条|个)(?:记录)?',
        'default': rf'({NAME})\s*(?:开关)?默认(?:值)?(?:为|是)?\s*(true|false|开启|关闭)',
        'required': rf'({NAME})\s*(?:必填|不能为 null|不得为 null|不能为空)',
        'state': rf'仅当\s*({NAME})\s*为\s*({NAME})\s*时允许(?:提交|保存|操作)',
        'return': rf'返回值(?:应|必须)?与输入(?:字段)?\s*({NAME})\s*一致',
        'field': rf'(?:输出|返回)(?:字段)?\s*({NAME})\s*(?:应|必须)?与输入(?:字段)?\s*({NAME})\s*一致',
    }
    for kind, pattern in patterns.items():
        if m := re.fullmatch(pattern, clause):
            return dict(kind=kind, field=m[1], value=m[2] if len(m.groups()) > 1 else None,
                        minimum=bool(re.search('至少|不少于', clause)))
    return None


def relevant(rule, analysis, line):
    """Do not pair an unrelated line with a clause just because both occur in the method."""
    facts = [f for f in analysis.facts if f['line'] == line]
    kind, name = rule['kind'], rule['field']
    if kind == 'limit':
        return any(f['kind'] == 'comparison' and f['operand'].endswith('.size()')
                   and f['operator'] in ('>', '<', '>=', '<=') and f['value'].isdigit()
                   and (not name or f['operand'] == name + '.size()') for f in facts)
    if kind == 'field':
        return rule['value'] in analysis.params and any(
            f['kind'] == 'write' and f['target'].endswith('.' + name) and
            f['target'].rsplit('.', 1)[0] in {r['expression'] for r in analysis.of('return')}
            for f in facts)
    if name not in analysis.params:
        return False
    if kind == 'return':
        if analysis.params == (name,) and analysis.body in ('return true;', 'return false;'):
            return any(f['kind'] == 'return' for f in facts)
        outputs = {f['expression'] for f in analysis.of('return')}
        return any((f['kind'] == 'return' and f['expression'] == name) or
                   (f['kind'] == 'write' and f['target'] in outputs and f['expression'] == name)
                   for f in facts)
    for f in facts:
        if f['kind'] != 'comparison' or f['operand'] != name or f['operator'] not in ('==', '!='):
            continue
        if kind == 'state' and f['value'] not in ('null', 'true', 'false') and not f['value'].isdigit():
            return True
        if kind == 'required' and f['value'] == 'null':
            return True
        if kind == 'default' and f['value'] == 'null':
            return any(t['line'] == line and name in t['branches'] and
                       {'true', 'false'}.intersection(t['branches']) for t in analysis.of('ternary'))
    return False


def _answer(ok, actual, trigger, control, **extra):
    return dict(conclusion=Conclusion.CONSISTENT if ok else Conclusion.INCONSISTENT,
                actual=actual, trigger=trigger, control=control,
                difference='局部实现符合条款' if ok else '局部实现与条款不符', **extra)


_REJECT = r'\s*(?:\{\s*return false;\s*\}|return false;)\s*'


def _limit(rule, body):
    guard = rf'if\s*\(\s*({NAME})\.size\(\)\s*(>=|>|<=|<)\s*(\d{{1,9}})\s*\)' + _REJECT
    m = re.search(guard, body)
    if not m or (rule['field'] and rule['field'] != m[1]) or re.match(r'0\d', m[3]):
        return None
    before, after = body[:m.start()].strip(), body[m.end():].strip()
    add = re.escape(m[1]) + rf'\.add\({NAME}\);'
    limit, threshold = int(rule['value']), int(m[3])
    if rule['minimum']:
        if before or after != 'return true;' or m[2] not in ('<', '<='):
            return None
        effective, expected, timing = threshold + (m[2] == '<='), limit, '当前数量，低于此值拒绝'
    else:
        if m[2] not in ('>', '>='):
            return None
        if not before and re.fullmatch(add + r'\s*return true;', after):
            timing, expected = '新增前', limit
        elif re.fullmatch(add, before) and after == 'return true;':
            timing, expected = '新增后（需另核实拒绝时回滚）', limit + 1
        else:
            return None
        effective = threshold + (m[2] == '>')
    low, high = sorted((effective, expected))
    control = high if rule['minimum'] else low - 1 if low else high
    return _answer(effective == expected, f'{timing} {m[1]}.size() {m[2]} {threshold} 时返回 false',
                   f'判断时数量={low}', f'判断时数量={control}，对照返回值')


def _output(rule, body):
    # Only a straight-line local variable or a parameter can establish a final value.
    name = rule['field']
    last = re.search(r'\breturn ([^;]+);$', body)
    if not last:
        return None
    output = last[1].strip()
    prefix = body[:last.start()].strip()
    values = []
    if prefix:
        if not re.fullmatch(NAME, output):
            return None
        for j, statement in enumerate(prefix.split(';')[:-1]):
            match = re.fullmatch(r'(?:(boolean|Boolean|int|String|var) )?' + re.escape(output)
                                 + r'\s*=\s*(.+)', statement.strip())
            if not match or (j == 0 and not match[1] and output != name) or (j and match[1]):
                return None
            values.append(match[2])
        if not prefix.endswith(';') or output == name:
            return None
        output = values[-1]
    escaped = re.escape(name)
    if rule['kind'] == 'default':
        # Earlier initializers can change the parameter before the fallback runs.
        if any(v not in ('true', 'false', 'null', name) for v in values[:-1]):
            return None
        m = re.fullmatch(escaped + r'\s*(==|!=)\s*null\s*\?\s*(\w+)\s*:\s*(\w+)', output)
        if not m:
            return None
        fallback, supplied = (m[2], m[3]) if m[1] == '==' else (m[3], m[2])
        if supplied != name or fallback not in ('true', 'false'):
            return None
        return _answer((fallback == 'true') == (rule['value'] in ('true', '开启')), output,
                       name + '=null', name + '=false / true')
    if any(not re.fullmatch(rf'(?:{escaped}|true|false|null|-?\d+)', v) for v in values + [output]):
        return None
    trigger, control = name + ' 与常量不同', name + '=' + output
    if output == name:
        trigger, control = '切换输入并核对原值', '保持输入不变'
    return _answer(output == name, '返回 ' + output, trigger, control,
                   corrected=output == name and any(v != name for v in values[:-1]), writes=values)


def validate(rule, analysis):
    body = analysis.body
    result = None
    if rule and not analysis.gap:
        kind = rule['kind']
        if kind == 'limit':
            result = _limit(rule, body)
        elif kind == 'field' and rule['value'] in analysis.params:
            field = re.escape(rule['field'])
            param = re.escape(rule['value'])
            match = re.fullmatch(rf'({NAME})\s+({NAME})\s*=\s*new \1\(\);\s*\2\.{field}\s*=\s*({param}|null|true|false);\s*return \2;', body)
            if match:
                result = _answer(match[3] == rule['value'], f'{field} = {match[3]}',
                                 f'{param} 不同于 {match[3]}', f'{param} 取另一合法值')
        elif rule['field'] in analysis.params:
            name = re.escape(rule['field'])
            if kind in ('return', 'default'):
                result = _output(rule, body)
            elif kind == 'required':
                m = re.fullmatch(r'if\s*\(\s*' + name + r'\s*(==|!=)\s*null\s*\)' + _REJECT + 'return true;', body)
                if m or body == 'return true;':
                    result = _answer(bool(m and m[1] == '=='), body, name + '=null', name + ' 提供有效值')
            elif kind == 'state':
                m = re.fullmatch(r'return ' + name + r'\s*(==|!=)\s*(?:\w+\.)?(\w+);', body)
                if m:
                    result = _answer(m[1] == '==' and m[2] == rule['value'], body,
                                     name + '=' + (m[2] if m[1] == '==' else '非允许状态'), name + '=' + rule['value'])
    return result or dict(conclusion=Conclusion.INSUFFICIENT, difference=analysis.gap or
                          ('无法确定控制流、计数时机或最终输出' if rule else '未建模条款，需人工核对'))
