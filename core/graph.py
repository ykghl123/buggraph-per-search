"""Validated source and relationship indexes for a caller-supplied graph."""

from collections import Counter, defaultdict
from hashlib import sha256
from pathlib import Path
import re

from .inputs import pending, rejected
from .evidence_policy import source_digest_gap
from .revision import business_source

CROSS = {'IMPLEMENTED_BY', 'EXERCISES'}
PARENT = {'HAS_CHILD', 'PARENT_OF'}
HIERARCHY = PARENT | {'HAS_BEHAVIOR'}
SEMANTIC = {'SAME_CONCEPT', 'APPLIES_TO', 'DEPENDS_ON', 'AFFECTS', 'USES_FIELD', 'SHARES_RULE',
            'SIMILAR_TO', 'PARALLEL_WITH', 'SYMMETRIC_WITH', 'SHARES_ENTITY'}
DEFINES = {'DEFINES_METHOD', 'DEFINES_FUNCTION'}
CALLABLE = {'Method', 'Function'}
ACCESSOR = re.compile(r'(?:get|set|is)[A-Z]')
_TRIVIAL = re.compile(
    r'\{\s*(?:return\s+(?:this\.)?\w+|(?:this\.)?\w+\s*=\s*\w+)\s*;\s*\}\s*$'
)
_STRINGS = r'''""".*?"""|'{3}.*?'{3}|"(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*' '''.strip()
_JAVA = re.compile(_STRINGS + r'|//[^\n]*|/\*.*?\*/', re.S)
_PYTHON = re.compile(_STRINGS + r'|#[^\n]*', re.S)
JS_SUFFIXES = {'.js', '.jsx', '.ts', '.tsx', '.mjs', '.cjs'}
_JS = re.compile(_STRINGS + r'|`(?:\\.|[^`\\])*`|//[^\n]*|/\*.*?\*/', re.S)
_FEATURE = re.compile(
    r'\b\w+(?:\.\w+)+(?=\s*\()|==|!=|>=|<=|&&|\|\||//=?|\*\*=?|[+*/%\-]=?|[<>]'
)
NUMBER = r'[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?'
_JAVA_CONSTANT = re.compile(
    rf'\s*(?:(?:private|public|protected)\s+)?static\s+final\s+\w+\s+(\w+)\s*=\s*({NUMBER})[fFdDlL]?;'
)
_PY_CONSTANT = re.compile(rf'([A-Z][A-Z_0-9]*)\s*(?::\s*\w+\s*)?=\s*({NUMBER})\s*(?:#.*)?$')


def tokens(text):
    text = re.sub(r'([a-z])([A-Z])', r'\1 \2', text).lower()
    result = set(re.findall(r'[a-z]{2,}|\d+(?:\.\d+)?', text))
    for group in re.findall('[一-龥]+', text):
        result.update(group[j:j + 2] for j in range(len(group) - 1))
    return result


def _code(body, suffix):
    # Preserve offsets and line numbers for evidence checks while hiding literals.
    pattern = _PYTHON if suffix == '.py' else _JS if suffix in JS_SUFFIXES else _JAVA
    return pattern.sub(lambda m: re.sub(r'[^\n]', ' ', m[0]), body)


def _constants(src, start, words, python):
    constants, values, contracts = {}, {}, {}
    pattern = _PY_CONSTANT if python else _JAVA_CONSTANT
    for j, line in enumerate(src[:start - 1], 1):
        match = pattern.match(line)
        if not match or match[1] not in words:
            continue
        constants[j] = line.strip()
        values[j] = match[2]
        if not python and j >= 2 and src[j - 2].strip().endswith('*/'):
            for row in range(j - 1, max(0, j - 12), -1):
                if '/*' in src[row - 1]:
                    contracts[j] = '\n'.join(src[row - 1:j - 1]).strip()
                    break
    return constants, values, contracts


def _properties(item, where):
    if not isinstance(item, dict) or not isinstance(item.get('properties', {}), dict):
        raise ValueError(f'{where}: expected an object with optional properties')
    return item.get('properties', {})


class Graph:
    def __init__(self, raw, doc_ids, source_root=None, *, fusion=False, scope=None, revision=None, blind=False):
        self.fusion = fusion
        self.clipped = Counter()
        self.pending_links = defaultdict(list)
        self.clipped_nodes = set()
        self.doc_ids = doc_ids
        self.notes = []
        self.links = defaultdict(list)
        self.proofs = defaultdict(dict)
        self.source_root = source_root.resolve() if source_root is not None else None
        self.revision, self.blind = revision, blind
        if self.source_root is not None and not self.source_root.is_dir():
            raise ValueError(f'Invalid source root: {source_root}')
        self.suffixes = JS_SUFFIXES | {'.java', '.py'}
        self.pairs = ()

        self.nodes, self.docs, self.edges = {}, {}, {}
        self.out, self.inc = defaultdict(list), defaultdict(list)
        self.cross, self.rules = defaultdict(list), defaultdict(set)
        self.owner, self.methods = {}, {}
        self.pending, self.usable = set(), set()
        self.citations = defaultdict(list)
        self.source_digests = {}
        self.source_paths = {}
        self._evidence = {}
        self.file_nodes = defaultdict(list)
        self.source_signals = {}
        self._excluded_methods = set()
        self.scoped = scope is not None
        if not isinstance(raw, dict) or not isinstance(raw.get('nodes'), list):
            raise ValueError('Expected a nodes list')
        for no, node in enumerate(raw['nodes']):
            props = _properties(node, f'node {no}')
            i = node.get('node_id', node.get('id'))
            if type(i) is not int or i in self.nodes:
                raise ValueError(f'Invalid or duplicate node id: {i!r}')
            labels = node.get('labels', [])
            if not isinstance(labels, list) or not all(isinstance(t, str) for t in labels):
                raise ValueError(f'Node {i}: invalid labels')
            self.nodes[i] = dict(node, labels=labels, properties=props)
            path = props.get('path')
            if CALLABLE.intersection(labels) and isinstance(path, str) and (
                    (self.blind and not business_source(path)) or (self.revision and not self.revision.applies(path, props))):
                self._excluded_methods.add(i)
            if 'File' in labels and isinstance(props.get('path'), str):
                self.file_nodes[props['path']].append(props)
            if i in doc_ids and not rejected(props) and {
                    'Requirement', 'AcceptanceCase', 'Rule', 'Case', 'Behavior', 'Scenario'}.intersection(labels):
                self.docs[i] = props.get('source_text') or props.get('evidence') or props.get('name') or ''

        self._index_edges(raw.get('relationships', []))
        files = {}
        # Resolve the intersection and budgets before any source file is opened.
        allowed = scope.restrict(self) if scope else None
        metadata_only = self.blind and self.source_root is not None
        for i, node in self.nodes.items():
            if allowed is not None and i not in allowed:
                continue
            if i in self._excluded_methods:
                continue
            if CALLABLE.intersection(node['labels']) and not rejected(node['properties']):
                self._index_method(i, node['properties'], files, metadata_only=metadata_only)
        if not self.methods and not self.scoped:
            raise ValueError('代码图没有 Method 或 Function')
        if revision and not self.source_paths:
            raise ValueError('融合图没有指定仓库别名下可读取的业务源码')

    def _proof(self, i, p):
        ev = p.get('evidence')
        if not isinstance(ev, dict) or not isinstance(ev.get('code'), str):
            return
        line, m = ev.get('line'), self.nodes[i]['properties']
        if ev.get('path') == m['path'] and type(line) is int and m['start_line'] <= line <= m['end_line']:
            self.proofs[i][line] = ev['code'].strip()

    def add_business_relations(self, edges, *, offset):
        """Index generated PRD edges without renumbering existing paths."""
        self._index_edges(edges, offset=offset)

    def _index_edges(self, edges, *, offset=0):
        if not isinstance(edges, list):
            raise ValueError('Expected a relationships list')
        seen = set()
        for no, edge in enumerate(edges, offset):
            props = _properties(edge, f'edge {no}')
            a, b, kind = edge.get('from_id'), edge.get('to_id'), edge.get('type')
            if any(type(i) is not int or i not in self.nodes for i in (a, b)):
                raise ValueError(f'Dangling edge {no}: {a!r} -> {b!r}')
            if not isinstance(kind, str) or not kind:
                raise ValueError(f'Edge {no}: missing type')
            if a in self._excluded_methods or b in self._excluded_methods:
                continue
            if 'id' in edge or 'relationship_id' in edge:
                eid = edge.get('relationship_id', edge.get('id'))
                if type(eid) not in (int, str) or eid in seen:
                    raise ValueError(f'Invalid or duplicate relationship id: {eid!r}')
                seen.add(eid)
            # Validate topology before filtering. Retained edges keep their input offsets.
            details = (props, self.nodes[a]['properties'], self.nodes[b]['properties'])
            if any(map(rejected, details)):
                continue
            direct_semantic = (kind in CROSS and props.get('match_strategy') in
                               ('MODEL_CITATION', 'LLM_SEMANTIC'))
            needs_review = direct_semantic and props.get('review_status') not in (
                'approved', 'reviewed', 'confirmed')
            hint = needs_review or any(map(pending, details))
            if kind in CROSS:
                self.citations[b].append((no, edge))  # retain pending edges for gap reporting only
                self._proof(b, props)
            if kind in DEFINES | CROSS | SEMANTIC | HIERARCHY | {'SHARES_FIELD', 'OVERRIDES', 'CALLS'}:
                self.links[a].append((b, kind, hint))
                self.links[b].append((a, '<' + kind, hint))
            if kind in CROSS and a not in self.docs:
                doc = self.nodes[a]['properties']
                self.docs[a] = doc.get('source_text') or doc.get('evidence') or doc.get('name') or ''
            if needs_review or pending(props):
                if kind not in HIERARCHY | SEMANTIC | {'SHARES_FIELD'}:
                    if self.fusion:
                        self.edges[no] = dict(edge, properties=props)
                        self.pending.add(no)
                        self.pending_links[a].append((b, kind, no, 'out'))
                        self.pending_links[b].append((a, kind, no, 'in'))
                    continue
                self.pending.add(no)
            self.edges[no] = edge if 'properties' in edge else dict(edge, properties=props)
            self.out[a].append((b, kind, no))
            self.inc[b].append((a, kind, no))
            if kind in CROSS:
                if a not in self.docs or CALLABLE.isdisjoint(self.nodes[b]['labels']):
                    raise ValueError(f'Edge {no}: expected document -> method or function')
                confidence = props.get('confidence', 1.0)
                if type(confidence) not in (int, float) or not 0 <= confidence <= 1:
                    raise ValueError(f'Edge {no}: invalid confidence')
                self.cross[a].append((b, no, confidence))
                self.rules[b].add(a)
            if kind in DEFINES:
                self.owner[b] = a

    def _source(self, i, path, files):
        if not isinstance(path, str) or not path or Path(path).is_absolute():
            raise ValueError(f'Node {i}: expected a relative source path')
        try:
            resolved = self.source_root / path
            if self.revision is None:
                resolved = resolved.resolve(strict=True)
            if (self.scoped or self.blind) and (resolved != self.source_root / path or '..' in Path(path).parts):
                raise ValueError(f'Node {i}: 授权范围不接受符号链接或父目录: {path}')
            if (not resolved.is_relative_to(self.source_root) or (self.revision is None and not resolved.is_file())
                    or Path(path).suffix not in self.suffixes or resolved.suffix not in self.suffixes):
                raise ValueError(f'Node {i}: source path not allowed: {path}')
            if resolved not in files:
                data = self.revision.read(path) if self.revision else resolved.read_bytes()
                self.source_digests[resolved] = sha256(data).hexdigest()
                files[resolved] = data.decode('utf-8').splitlines()
            if self.revision or self.blind:
                gap = source_digest_gap(self.source_digests[resolved], self.nodes[i]['properties'],
                                        self.file_nodes[path])
                if gap:
                    raise ValueError(f'指定快照与图谱源码未对齐：{path}；{gap}')
            self.source_paths[path] = resolved.relative_to(self.source_root)
        except (OSError, RuntimeError, UnicodeError) as exc:
            raise ValueError(f'Node {i}: cannot read source: {path}') from exc
        return files[resolved]

    def load_blind_sources(self, ids):
        """Open only the located methods, not a graph-wide source tree."""
        files = {}
        for i in ids:
            self._index_method(i, self.nodes[i]['properties'], files)

    def _index_method(self, i, props, files, *, metadata_only=False):
        """Index a method span, reading its source only outside metadata-only mode."""
        path, name = props.get('path'), props.get('name')
        start, end = props.get('start_line'), props.get('end_line')
        if not (isinstance(path, str) and path and isinstance(name, str) and name.strip()
                and type(start) is int and type(end) is int and 1 <= start <= end):
            raise ValueError(f'方法 #{i} 缺少有效名称或行号')
        if self.source_root is None or metadata_only:
            owner = self.nodes[self.owner[i]]['properties'].get('name', '') if i in self.owner else ''
            params = props.get('param_types') or []
            signature = f"{owner + '.' if owner else ''}{name}({','.join(params)})"
            self.methods[i] = dict(id=i, name=name, path=path, start_line=start, end_line=end,
                                   owner=owner, signature=signature, declaration=start, param_types=params,
                                   package=str(Path(path).parent), features=tokens(name) - {'get', 'set', 'is'},
                                   lines={}, evidence_lines=[])
            self.usable.add(i)
            return
        src = self._source(i, path, files)
        start, end = props.get('start_line'), props.get('end_line')
        if (not isinstance(name, str) or not name.strip() or type(start) is not int
                or type(end) is not int or not 1 <= start <= end <= len(src)):
            raise ValueError(f'Node {i}: invalid name or source range in {path}')
        lines = {j: src[j - 1].strip() for j in range(start, end + 1)}
        suffix = Path(path).suffix
        python = suffix == '.py'
        code = _code('\n'.join(lines.values()), suffix)
        rows = dict(enumerate(code.split('\n'), start))
        # Some producers omit name_start_line (e.g. decorated functions).
        row = props.get('name_start_line')
        if row is not None and (type(row) is not int or row not in rows):
            raise ValueError(f'Node {i}: invalid name_start_line in {path}')
        if not re.search(r'(?<![\w$])' + re.escape(name) + r'(?![\w$])',
                         code if row is None else rows[row]):
            raise ValueError(f'Node {i}: name does not match source in {path}')
        owner = self.nodes[self.owner[i]]['properties'].get('name') if i in self.owner else ''
        owner = owner or ''
        if not isinstance(owner, str):
            raise ValueError(f'Node {i}: invalid owner name')
        params = props.get('param_types') or []
        if not isinstance(params, (list, tuple)) or not all(isinstance(p, str) for p in params):
            raise ValueError(f'Node {i}: invalid param_types')
        signature = f"{owner + '.' if owner else ''}{name}({','.join(params)})"
        words = set(re.findall(r'\b\w+\b', code))
        constants, values, contracts = ({}, {}, {}) if suffix in JS_SUFFIXES else _constants(src, start, words, python)
        self.methods[i] = dict(
            id=i, name=name, owner=owner, signature=signature, path=path,
            package=str(Path(path).parent), doc=props.get('docstring') or '', lines=lines,
            constants=constants, constant_values=values, contracts=contracts, param_types=params,
            declaration=row or start, start_line=start, end_line=end,
            features=words | set(_FEATURE.findall(code)),
        )
        self._evidence[i] = {j for j, s in rows.items() if s.strip(' \t{};')}
        self.methods[i]['evidence_lines'] = sorted(self._evidence[i])
        if python:
            if name not in ('__init__', '__new__'):
                self.usable.add(i)
        elif suffix in JS_SUFFIXES:
            if owner != name and ('{' in code or '=>' in code):
                self.usable.add(i)
        elif owner != name and '{' in code and not (ACCESSOR.match(name) and _TRIVIAL.search(code)):
            self.usable.add(i)

    def neighbors(self, i, types, direction='both'):
        edges = []
        if direction != 'in':
            edges.extend(self.out.get(i, ()))
        if direction != 'out':
            edges.extend(self.inc.get(i, ()))
        return self.bounded(i, sorted((j, k) for j, kind, k in edges if kind in types))

    def bounded(self, i, rows):
        if self.fusion and len(rows) > 512:
            self.clipped_nodes.add(i)
            return rows[:512]
        return rows

    def recall_neighbors(self, i, types, direction='both'):
        extra = sorted((j, k) for j, kind, k, d in self.pending_links.get(i, ())
                       if kind in types and direction in ('both', d))
        return self.bounded(i, self.neighbors(i, types, direction) + extra)

    def walk(self, start, types, depth, direction='both'):
        def visit(ids, refs):
            if len(refs) >= depth:
                return
            seen = set()
            for j, k in self.neighbors(ids[-1], types, direction):
                pair = (j, self.edges[k]['type'])
                if j in ids or pair in seen:
                    continue
                seen.add(pair)
                yield ids + [j], refs + [k]
                yield from visit(ids + [j], refs + [k])

        yield from visit([start], [])

    def path(self, ids, refs, inferred=None):
        if len(ids) != len(refs) + 1 or any(type(i) is not int or i not in self.nodes for i in ids):
            raise ValueError('Invalid path length or unknown node')
        steps = []
        for a, b, k in zip(ids, ids[1:], refs):
            if k is None and inferred:
                steps.append({'inferred': inferred})
                continue
            edge = self.edges.get(k) if type(k) is int else None
            if not edge or {a, b} != {edge['from_id'], edge['to_id']}:
                raise ValueError(f'Disconnected path step: {a} -> {b} via {k}')
            steps.append(dict(edge_index=k, type=edge['type'], reverse=edge['from_id'] != a))
        return dict(nodes=ids, steps=steps, hops=len(refs), unreviewed=bool(self.pending.intersection(refs)))

    def check(self, i, path, lines):
        if type(i) is not int or i not in self.methods or path != self.methods[i]['path']:
            raise ValueError('Invalid method or source path')
        try:
            evidence = list(lines)
        except TypeError as exc:
            raise ValueError('Expected evidence line numbers') from exc
        if not evidence or any(type(j) is not int or j not in self._evidence[i] for j in evidence):
            raise ValueError(f'Node {i}: invalid evidence lines')
