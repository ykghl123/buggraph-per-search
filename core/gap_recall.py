"""Graph-gap fallbacks and sibling recall for the fusion seed pool.

Source-derived links are never added to the graph: they appear only as inferred
path steps, so edge offsets stay unchanged and ``_quality`` discounts them.
Channels:
  文本调用方   callers found by source text where the graph has no CALLS edge
  同类离群     short sibling methods whose shape or read field departs from the family
  下游续接     downstream calls that pass interfaces or start from same-class methods
  同调用方兄弟 / 兄弟下一层  other callees of the seed's callers, and one layer below them
"""
from collections import Counter, defaultdict
import re

from .graph import ACCESSOR, DEFINES, tokens

TEXT_CALLER, OUTLIER, DOWNSTREAM, SIBLING, SIBLING_CHILD = '文本调用方', '同类离群', '下游续接', '同调用方兄弟', '兄弟下一层'
CHANNELS = (TEXT_CALLER, OUTLIER, DOWNSTREAM, SIBLING, SIBLING_CHILD)
IMPLEMENTATION = {'OVERRIDES', 'IMPLEMENTS'}
GENERIC = {'get', 'set', 'is', 'has', 'to', 'of', 'do', 'on'}
VERBS = {'get', 'is', 'has', 'set', 'list', 'find', 'query', 'build', 'to', 'of', 'can', 'should', 'sub', 'type'}
MAX_FILES, MAX_TEXT_CALLERS = 20000, 30
SHORT_LINES, MIN_FAMILY, MAJORITY = 8, 3, .6
MAX_DEPTH, MAX_DOWNSTREAM, MAX_START_SIBLINGS, UTILITY_FAN_IN = 5, 40, 20, 20
MAX_CALLERS, MAX_SIBLINGS, MAX_CHILDREN = 5, 20, 10
MAX_IMPLS = 5

_COMMENT = re.compile(r'/\*.*?\*/|//[^\n]*', re.S)
_STRING = re.compile(r'"(?:\\.|[^"\\\n])*"')
_PACKAGE = re.compile(r'^\s*package\s+([\w.]+)\s*;', re.M)
_CLASS = re.compile(r'\bclass\s+(\w+)\s*(?:<[^{]*?>)?\s*(?:extends\s+[\w.<>, ?]+?\s*)?implements\s+([\w.<>, ?\s]+?)\s*\{', re.S)
_INTERFACE = re.compile(r'\binterface\s+(\w+)')
_FIELD = re.compile(r'^\s*(?:(?:private|protected|public|static|final|volatile|transient)\s+)*'
                    r'[\w.]+(?:<[^;=()]*>)?(?:\[\])?\s+(\w+)\s*(?:=|;)')


class _Sources:
    """Read authorized Java files once per graph; never outside ``g.source_paths``."""

    def __init__(self, g):
        self.g, self.text = g, {}
        self.by_path = defaultdict(list)
        for i, m in g.methods.items():
            self.by_path[m['path']].append(i)
        self.paths = sorted(p for p in self.by_path if p.endswith('.java') and p in g.source_paths)
        if len(self.paths) > MAX_FILES:
            g.clipped['gap_files'] += len(self.paths) - MAX_FILES
            self.paths = self.paths[:MAX_FILES]
        self._impl = None

    def read(self, path):
        if path not in self.text:
            try:
                raw = (self.g.source_root / self.g.source_paths[path]).read_text(encoding='utf-8')
            except (OSError, UnicodeError, KeyError):
                raw = ''
            self.text[path] = raw
        return self.text[path]

    def enclosing(self, path, line):
        inside = [i for i in self.by_path.get(path, ())
                  if self.g.methods[i]['start_line'] <= line <= self.g.methods[i]['end_line']]
        return min(inside, key=lambda i: self.g.methods[i]['end_line'] - self.g.methods[i]['start_line'],
                   default=None)

    def implementations(self):
        """Interface simple name -> sorted implementing classes [(class, path)], plus declared interfaces."""
        if self._impl is None:
            impl, ifaces = defaultdict(set), set()
            for path in self.paths:
                code = _COMMENT.sub(' ', self.read(path))
                ifaces.update(_INTERFACE.findall(code))
                for cls, names in _CLASS.findall(code):
                    for name in re.sub(r'<[^<>]*>', '', names).split(','):
                        name = name.strip().split('.')[-1]
                        if name:
                            impl[name].add((cls, path))
            self._impl = ({k: sorted(v) for k, v in impl.items()}, ifaces)
        return self._impl


def _sources(g):
    if not hasattr(g, '_gap_sources'):
        g._gap_sources = _Sources(g)
    return g._gap_sources


def _path(g, ids, refs, infos):
    """Build a path whose ``None`` refs carry their own inferred step."""
    first = next((x for x in infos if x), None)
    path = g.path(ids, refs, first)
    for n, info in enumerate(infos):
        if info:
            path['steps'][n] = {'inferred': info}
    return path


def _repo(g, i):
    m = g.methods[i]
    return g.nodes[i]['properties'].get('source_project') or m['path'].split('/')[0]


def _owner_edge(g, i):
    rows = g.neighbors(i, DEFINES, 'in')
    return rows[0] if rows else (None, None)


def _trivial(g, i):
    m = g.methods[i]
    return bool(ACCESSOR.match(m['name'])) and m['end_line'] - m['start_line'] <= 2


def _calls_out(g, i):
    return [(j, k) for j, k in g.neighbors(i, {'CALLS'}, 'out') if j in g.methods and j != i]


def _fan_in(g, i):
    return len({j for j, _ in g.neighbors(i, {'CALLS'}, 'in')})


def impls(g, m):
    """Implementations of interface method ``m``: graph links first, then ``class X implements I``.

    Returns [(target, ids, refs, infos)] where ``ids`` are the nodes after ``m`` (ending at ``target``),
    so a caller appends them to a path that already ends at ``m``.
    """
    method = g.methods[m]
    found = []
    for j, k in g.recall_neighbors(m, IMPLEMENTATION, 'in'):
        if j in g.methods and j != m:
            found.append((j, [j], [k], [None]))
    owner, k0 = _owner_edge(g, m)
    if not found and owner is not None:
        for cls, k1 in g.neighbors(owner, {'IMPLEMENTS', 'INHERITS'}, 'in'):
            for j, k2 in g.neighbors(cls, DEFINES, 'out'):
                t = g.methods.get(j)
                if t and t['name'] == method['name'] and len(t['param_types']) == len(method['param_types']):
                    found.append((j, [owner, cls, j], [k0, k1, k2], [None, None, None]))
    if found or g.source_root is None:
        return found[:MAX_IMPLS]
    src = _sources(g)
    table, ifaces = src.implementations()
    iface = method['owner']
    if iface not in ifaces and 'Interface' not in g.nodes.get(owner, {}).get('labels', ()):
        return []
    for cls, path in table.get(iface, ()):
        for j in src.by_path.get(path, ()):
            t = g.methods[j]
            if t['owner'] != cls or t['name'] != method['name'] or len(t['param_types']) != len(method['param_types']):
                continue
            if t['param_types'] and method['param_types'] and t['param_types'] != method['param_types']:
                continue
            found.append((j, [j], [None], [dict(kind='source_implements', interface=iface, impl=cls, file=path)]))
    return found[:MAX_IMPLS]


def _resolve(g, j):
    """Expand a body-less interface method to its implementations; otherwise keep ``j``."""
    if j in g.usable:
        return [(j, [], [], [])]
    return [(t, ids, refs, infos) for t, ids, refs, infos in impls(g, j)]


def text_callers(g, root):
    """Strong textual call sites of ``root`` that the graph does not connect."""
    if g.source_root is None:
        return []
    src = _sources(g)
    m = g.methods[root]
    cls, name = m['owner'], m['name']
    if not cls or m['path'] not in g.source_paths:
        return []
    package = (_PACKAGE.search(src.read(m['path'])) or [None, ''])[1]
    fqn = f'{package}.{cls}' if package else cls
    known = {j for j, _ in g.neighbors(root, {'CALLS'}, 'in')} | {root}
    static = re.compile(rf'\b{cls}\s*\.\s*{name}\s*\(|\b{cls}\s*::\s*{name}\b')
    local = re.compile(rf'(?<![\w.]){name}\s*\(|\bthis\s*(?:\.|::)\s*{name}\b')
    member = re.compile(rf'\.\s*{name}\s*\(')
    typed = re.compile(rf'\b{cls}(?:<[^<>;]*>)?\s+(\w+)\s*[;=,)]')
    found = {}
    for path in src.paths:
        raw = src.read(path)
        if name not in raw:
            continue
        same = path == m['path']
        code = _STRING.sub('""', _COMMENT.sub(lambda x: re.sub(r'[^\n]', ' ', x[0]), raw))
        file_package = (_PACKAGE.search(code) or [None, ''])[1]
        visible = same or file_package == package or re.search(rf'\bimport\s+{re.escape(fqn)}\s*;', code)
        if not visible:
            continue
        variables = set(typed.findall(code))
        for n, line in enumerate(code.split('\n'), 1):
            if name not in line:
                continue
            kind = ('static' if static.search(line) else 'local' if same and local.search(line) else
                    'typed' if variables and any(re.search(rf'\b{v}\s*\.\s*{name}\s*\(', line) for v in variables)
                    else None)
            if kind is None:
                continue
            caller = src.enclosing(path, n)
            if caller is None or caller in known or caller in found:
                continue
            found[caller] = dict(kind='text_caller', file=path, line=n, match=kind)
            if len(found) >= MAX_TEXT_CALLERS:
                g.clipped['gap_text_callers'] += 1
                return sorted(found.items())
    return sorted(found.items())


def _class_fields(g, path):
    src = _sources(g)
    lines = src.read(path).split('\n')
    ranges = [(g.methods[i]['start_line'], g.methods[i]['end_line']) for i in src.by_path.get(path, ())]
    fields = set()
    for n, line in enumerate(lines, 1):
        if any(a <= n <= b for a, b in ranges) or re.match(r'\s*(?:package|import)\b', line):
            continue
        match = _FIELD.match(_COMMENT.sub(' ', line))
        if match and match[1] not in ('return', 'new'):
            fields.add(match[1])
    return fields


def _body(m):
    code = _STRING.sub('""', _COMMENT.sub(' ', '\n'.join(m['lines'][n] for n in sorted(m['lines']))))
    start, end = code.find('{'), code.rfind('}')
    return ' '.join(code[start + 1:end].split()) if 0 <= start < end else ''


def _words(name):
    return tokens(name) - VERBS


def _params(m):
    """Parameter names from the declaration; they shadow same-named class fields."""
    head = ' '.join(m['lines'][n] for n in sorted(m['lines'])).split('{', 1)[0]
    match = re.search(r'\(([^()]*)\)', head)
    return {p.split()[-1] for p in match[1].split(',') if p.split()} if match else set()


def _related(g, root, j):
    """A sibling callee belongs to the seed's family when the names share a non-generic word."""
    return bool((tokens(g.methods[root]['name']) - GENERIC) & (tokens(g.methods[j]['name']) - GENERIC))


def sibling_outliers(g, root):
    """Short same-class methods that differ from their family's shape or read another family member's data."""
    if g.source_root is None:
        return []
    owner, k0 = _owner_edge(g, root)
    if owner is None:
        return []
    path = g.methods[root]['path']
    fields = _class_fields(g, path)
    base = _words(g.methods[root]['name'])
    members = {}
    for j, k in g.neighbors(owner, DEFINES, 'out'):
        t = g.methods.get(j)
        if not t or not t['lines'] or t['end_line'] - t['start_line'] + 1 > SHORT_LINES:
            continue
        if j != root and len(base & _words(t['name'])) < 2:
            continue
        body = _body(t)
        read = sorted(f for f in fields - _params(t) if re.search(rf'\b{f}\b', body))
        shape = body
        for f in read:
            shape = re.sub(rf'\b{f}\b', 'F', shape)
        verb = re.match(r'[a-z]+', t['name'])
        members[j] = dict(edge=k, group=(verb[0] if verb else '', len(t['param_types'])), shape=shape, read=read,
                          words=tokens(t['name']))
    groups = defaultdict(list)
    for j, info in members.items():
        groups[info['group']].append(j)
    found = []
    for key, ids in sorted(groups.items()):
        if len(ids) < MIN_FAMILY:
            continue
        # The seed is known to be wrong, so the majority is taken over the other members.
        others = [j for j in ids if j != root]
        shapes = Counter(members[j]['shape'] for j in others)
        common, count = shapes.most_common(1)[0]
        for j in sorted(others):
            info, reasons = members[j], []
            if count >= 2 and count >= MAJORITY * len(others) and info['shape'] != common:
                reasons.append(dict(kind='shape_outlier', majority=common[:160], own=info['shape'][:160]))
            if len(info['read']) == 1:
                names = set().union(*(members[o]['words'] for o in ids if o != j))
                field_words = tokens(info['read'][0])
                borrowed = sorted(w for w in field_words - info['words'] - VERBS if w in names and not w.isdigit())
                own = sorted(info['words'] - field_words - VERBS)
                if borrowed and own:
                    reasons.append(dict(kind='name_field_mismatch', field=info['read'][0], borrowed=borrowed, own=own))
            if reasons:
                found.append((j, [root, owner, j], [k0, info['edge']], reasons))
    return found


def deep_downstream(g, root, project):
    """Downstream calls past interfaces, beyond ``call_depth``, or from same-class methods when the seed calls nothing."""
    repo = _repo(g, root)
    starts = [([root], [], [], False)]
    if not _calls_out(g, root):
        owner, k0 = _owner_edge(g, root)
        if owner is not None:
            siblings = [(j, k) for j, k in g.neighbors(owner, DEFINES, 'out')
                        if j != root and j in g.usable and not _trivial(g, j)]
            if len(siblings) > MAX_START_SIBLINGS:
                g.clipped['gap_start_siblings'] += len(siblings) - MAX_START_SIBLINGS
            starts += [([root, owner, j], [k0, k], [None, None], True) for j, k in siblings[:MAX_START_SIBLINGS]]
    seen, found, queue = {root}, [], []
    for ids, refs, infos, from_sibling in starts:
        seen.add(ids[-1])
        queue.append((ids, refs, infos, 0, False, from_sibling))
    while queue:
        ids, refs, infos, depth, via_impl, from_sibling = queue.pop(0)
        if depth >= MAX_DEPTH:
            continue
        for j, k in _calls_out(g, ids[-1]):
            if _repo(g, j) != repo:
                continue
            for target, more_ids, more_refs, more_infos in _resolve(g, j):
                hop_ids, hop_refs, hop_infos = ids + [j] + more_ids, refs + [k] + more_refs, infos + [None] + more_infos
                if target in seen or len(set(hop_ids)) != len(hop_ids):
                    continue
                seen.add(target)
                implemented = via_impl or bool(more_refs)
                if (implemented or from_sibling or depth + 1 > project.call_depth) and not _trivial(g, target):
                    found.append(_path(g, hop_ids, hop_refs, hop_infos))
                    if len(found) >= MAX_DOWNSTREAM:
                        g.clipped['gap_downstream'] += 1
                        return found
                if _fan_in(g, target) <= UTILITY_FAN_IN:
                    queue.append((hop_ids, hop_refs, hop_infos, depth + 1, implemented, from_sibling))
    return found


def caller_siblings(g, root, callers):
    """Other callees of the seed's callers, and the layer they call."""
    repo = _repo(g, root)
    rows = [(c, [root, c], [k], [None]) for c, k in g.neighbors(root, {'CALLS'}, 'in') if c in g.methods]
    rows += [(c, [root, c], [None], [info]) for c, info in callers]
    if len(rows) > MAX_CALLERS:
        g.clipped['gap_callers'] += len(rows) - MAX_CALLERS
    found, seen = [], {root}
    for c, ids, refs, infos in rows[:MAX_CALLERS]:
        siblings = 0
        for j, k in _calls_out(g, c):
            if j == root or _repo(g, j) != repo or siblings >= MAX_SIBLINGS:
                continue
            for s, more_ids, more_refs, more_infos in _resolve(g, j):
                if s in seen or s == root or _trivial(g, s) or not _related(g, root, s):
                    continue
                s_ids = ids + [j] + more_ids
                s_refs, s_infos = refs + [k] + more_refs, infos + [None] + more_infos
                if len(set(s_ids)) != len(s_ids):
                    continue
                seen.add(s)
                siblings += 1
                found.append((SIBLING, _path(g, s_ids, s_refs, s_infos)))
                children = 0
                for t, h in _calls_out(g, s):
                    if children >= MAX_CHILDREN or _repo(g, t) != repo:
                        continue
                    for u, u_ids, u_refs, u_infos in _resolve(g, t):
                        if u in seen or _trivial(g, u):
                            continue
                        c_ids = s_ids + [t] + u_ids
                        if len(set(c_ids)) != len(c_ids):
                            continue
                        seen.add(u)
                        children += 1
                        found.append((SIBLING_CHILD, _path(g, c_ids, s_refs + [h] + u_refs, s_infos + [None] + u_infos)))
    return found


def collect(g, roots, project, pool):
    """Offer gap-fallback channels for every seed root. Source-only parts are skipped without ``--source-root``."""
    if g.source_root is None and 'gap_no_source' not in g.clipped:
        g.notes.append('未提供源码，跳过源码兜底（implements 解析、文本调用点、同类离群）；同调用方兄弟仍按图谱召回。')
        g.clipped['gap_no_source'] = 0
    for root in roots:
        callers = text_callers(g, root)
        for c, info in callers:
            pool.offer(TEXT_CALLER, g.path([root, c], [None], info))
        for j, ids, refs, reasons in sibling_outliers(g, root):
            path = g.path(ids, refs)
            path['steps'][-1]['outlier'] = reasons
            pool.offer(OUTLIER, path)
        for path in deep_downstream(g, root, project):
            pool.offer(DOWNSTREAM, path)
        for channel, path in caller_siblings(g, root, callers):
            pool.offer(channel, path)
