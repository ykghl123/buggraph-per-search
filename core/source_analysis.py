"""Local Java observations, not a compiler. Never open files or evaluate expressions."""
from dataclasses import dataclass
from pathlib import Path
import re

from .graph import _JAVA


NAME = r'[a-zA-Z_$][\w$]*'
REF = rf'{NAME}(?:\.{NAME})*'
_WRITE = re.compile(rf'(?<![.\w$])({REF})\s*(=(?!=)|[+*/-]=)\s*([^;{{}}]+);')
_TEST = re.compile(rf'({REF}(?:\(\))?)\s*(>=|<=|==|!=|>|<)\s*(-?\d+|{REF})')
_COLLECTION = {'add', 'addAll', 'remove', 'clear', 'size', 'isEmpty', 'filter', 'map', 'flatMap',
               'distinct', 'collect', 'toList', 'toSet', 'stream', 'put', 'contains', 'forEach'}


@dataclass(frozen=True)
class Analysis:
    node: int
    name: str
    path: str
    body: str = ''
    params: tuple = ()
    facts: tuple = ()
    gap: str = ''

    def of(self, kind):
        return [f for f in self.facts if f['kind'] == kind]


def _mask(match):
    # Preserve line and column offsets; a hidden string is not an empty expression.
    value = re.sub(r'[^\n]', ' ', match[0])
    return value if match[0].startswith('/') else '@' + value[1:]


def _end(text, start, left, right):
    depth = 0
    for n in range(start, len(text)):
        if text[n] == left:
            depth += 1
        elif text[n] == right:
            depth -= 1
            if not depth:
                return n
    return None


def _observations(body, first):
    facts = []

    def add(at, kind, expr, **details):
        expr = ' '.join(expr.split())
        fields = [v for v in re.findall(REF, expr) if v not in ('true', 'false', 'null', 'new')]
        facts.append(dict(line=first + body.count('\n', 0, at), kind=kind, expression=expr,
                          fields=fields, **details))

    for m in re.finditer(r'\b(if|switch)\s*\(', body):
        end = _end(body, m.end()-1, '(', ')')
        if end is not None:
            action = re.split('[;{}]', body[end+1:].lstrip().removeprefix('{'), 1)[0].strip()
            add(m.start(), m[1], body[m.end():end], action=action)
    for m in re.finditer(r'\b(else|default)\b|\b(case)\s+([^:;{}]+?)(?::|->)', body):
        action = re.split('[;{}]', body[m.end():].lstrip(' \t\n:{'), 1)[0].strip()
        add(m.start(), m[1] or m[2], m[3] or m[1], action=action)
    for m in re.finditer(r'\b(return|throw)\b([^;{}]*);', body):
        add(m.start(), m[1], m[2], early=bool(body[m.end():].strip(' \t\n}')))
    for m in _WRITE.finditer(body):
        add(m.start(), 'write', m[3], target=m[1], operator=m[2])
    for m in _TEST.finditer(body):
        add(m.start(), 'comparison', m[0], operand=m[1], operator=m[2], value=m[3])
    for m in re.finditer(r'(?:^|(?<=[;{}]))([^;{}?]+)\?([^:;{}]+):([^;{}]+)', body):
        add(m.start(1) + len(m[1]) - len(m[1].lstrip()), 'ternary', m[0],
            branches=[m[2].strip(), m[3].strip()])
    for m in re.finditer(rf'\b({REF})\s*\(', body):
        name = m[1].split('.')[-1]
        if name in ('if', 'switch', 'for', 'while', 'catch'):
            continue
        end = _end(body, m.end()-1, '(', ')')
        if end is None:
            continue
        args = body[m.end():end].strip()
        add(m.start(), 'collection' if name in _COLLECTION else 'call', args, target=m[1])
        if name.startswith('set') and len(name) > 3 and name[3].isupper():
            add(m.start(), 'write', args, target=m[1].removesuffix(name) + name[3].lower() + name[4:],
                operator='setter')
    return tuple(sorted(facts, key=lambda f: f['line']))


def analyze(method):
    key = (method['id'], method['name'], method['path'])
    if not method['lines']:
        return Analysis(*key, gap='未指定源码，无法核对方法体')
    if Path(method['path']).suffix != '.java':
        return Analysis(*key, gap='当前语言仅沿用原源码特征，不支持 Java 静态规则核对')
    raw = '\n'.join(method['lines'].values())
    if len(raw) > 64000 or raw.count('(') > 500 or '\\u' in raw:
        return Analysis(*key, gap='方法过大或包含 Unicode 转义，需人工核对')
    code = _JAVA.sub(_mask, raw)
    opening = code.find('{')
    header = code[:opening]
    signature = re.fullmatch(r'[^;{}=]+?\s+(' + re.escape(key[1]) + r')\s*\(([^(){};]*)\)'
                             r'\s*(?:throws [\w.,\s]+)?\s*', header)
    end = _end(code, opening, '{', '}') if opening >= 0 else None
    start = method['start_line']
    if (not signature or end is None or code[end+1:].strip() or not code.split('\n')[0].strip()
            or start + code.count('\n', 0, end) != method['end_line']
            or re.search(r'["\']|/\*|\*/', code)):
        return Analysis(*key, gap='方法声明、起止行或语法无法可靠核对')
    body = code[opening+1:end]
    params = tuple(re.findall(r'\b(' + NAME + r')\s*(?=,|$)', signature[2]))
    return Analysis(*key, ' '.join(body.split()), params, _observations(body, start + header.count('\n')))


def compare(seed, target):
    """Report structural differences only. Never transfer the seed contract."""
    differences = []
    if seed.gap or target.gap:
        return differences
    for kind in ('if', 'else', 'switch', 'case', 'default', 'comparison', 'write', 'ternary',
                 'collection', 'call', 'return', 'throw'):
        def sequence(source):
            return [(f.get('target'), f['expression'], f.get('operator'), f.get('action')) for f in source.of(kind)]
        if sequence(seed) != sequence(target):
            differences.append(dict(seed=seed.node, target=target.node, kind=kind,
                                    seed_lines=[f['line'] for f in seed.of(kind)],
                                    target_lines=[f['line'] for f in target.of(kind)]))
    return differences
