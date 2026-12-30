"""Read three-graph exports without opening any source paths named in the data."""
import json
from collections import Counter
from hashlib import sha256
from pathlib import Path

CALLABLE = {'Method', 'Function'}
CROSS = {'IMPLEMENTED_BY', 'EXERCISES'}
SEMANTIC = {'HAS_CHILD', 'PARENT_OF', 'HAS_BEHAVIOR', 'SAME_CONCEPT', 'APPLIES_TO',
            'DEPENDS_ON', 'AFFECTS', 'USES_FIELD', 'SHARES_RULE', 'SIMILAR_TO',
            'PARALLEL_WITH', 'SYMMETRIC_WITH', 'SHARES_ENTITY'}
CODE = {'CALLS', 'SHARES_FIELD', 'OVERRIDES', 'DEFINES_METHOD', 'DEFINES_FUNCTION',
        'ACCEPTS', 'RETURNS', 'INSTANTIATES', 'IMPLEMENTS', 'INHERITS'}


def load(path, *, fingerprint=None):
    if not path.is_file():
        raise ValueError(f'缺少普通文件：{path}')
    payload = path.read_bytes()
    if fingerprint is not None:
        fingerprint['merged_sha256'] = sha256(payload).hexdigest()
    data = json.loads(payload.decode('utf-8-sig'))
    if not isinstance(data, dict):
        raise ValueError(f'{path.name} 顶层须为 JSON 对象')
    return data


def graph(path, versions=None, *, side='code'):
    fingerprints = versions.get('fingerprints') if versions is not None else None
    digest = {} if fingerprints is not None else versions if side == 'merged' else None
    data = load(path, fingerprint=digest)
    if fingerprints is not None:
        name = 'code/' + path.name if side == 'shard' else side
        fingerprints[name] = digest['merged_sha256']
        if side == 'merged':
            versions['merged_sha256'] = digest['merged_sha256']
    meta = data.get('metadata', {})
    if versions is not None and isinstance(meta, dict) and 'snapshot' in meta:
        versions.setdefault('snapshots', []).append(meta['snapshot'])
        if side != 'shard':
            versions.setdefault('stamped', set()).add(side)
    if not isinstance(data.get('nodes'), list) or not isinstance(data.get('relationships'), list):
        raise ValueError(f'{path.name} 缺少 nodes 或 relationships 数组')
    nodes = {}
    for node in data['nodes']:
        i = node.get('node_id', node.get('id'))
        if (type(i) is not int or i in nodes or not isinstance(node.get('labels'), list)
                or not isinstance(node.get('properties'), dict)):
            raise ValueError(f'{path.name} 中有无效或重复节点')
        nodes[i] = node
    for edge in data['relationships']:
        if (any(type(edge.get(k)) is not int or edge[k] not in nodes for k in ('from_id', 'to_id'))
                or not isinstance(edge.get('type'), str) or not isinstance(edge.get('properties', {}), dict)):
            raise ValueError(f'{path.name} 中有悬空或无效关系')
    return nodes, data['relationships'], data.get('metadata', {})


def edge_key(edge, mapping=None):
    a, b = edge['from_id'], edge['to_id']
    if mapping is not None:
        a, b = mapping[a], mapping[b]
    p = edge.get('properties', {})
    return a, b, edge['type'], p.get('review_status'), bool(p.get('depends_on_unreviewed_edge'))


def check_docs(path, merged, meta, remaining, versions=None):
    docs, edges, _ = graph(path, versions, side='prd')
    raw = meta.get('document_id_map', {str(i): i for i in docs})
    if not docs or set(raw) != {str(i) for i in docs}:
        raise ValueError('需求图与融合图的 document_id_map 不匹配')
    ids = {i: raw[str(i)] for i in docs}
    if len(set(ids.values())) != len(ids) or any(type(i) is not int for i in ids.values()):
        raise ValueError('需求节点映射无效')
    for old, node in docs.items():
        other = merged.get(ids[old])
        p = dict(node['properties'])
        for key in ('owner_id', 'parent_id'):
            if p.get(key) is not None:
                p[key] = ids[p[key]]
        # The graph linker replaces the row with its exact quote.
        if p.get('evidence') and other and 'source_row' in other['properties']:
            p.setdefault('source_row', p.get('source_text', ''))
            p['source_text'] = p['evidence']
        if (not other or not set(node['labels']).issubset(other['labels'])
                or CALLABLE.intersection(other['labels']) or p != other['properties']):
            raise ValueError(f'需求图与融合图不匹配：PRD #{old}')
    remaining.subtract(edge_key(e, ids) for e in edges if e['type'] in SEMANTIC)
    return {new: old for old, new in ids.items()}


def check_code(path, merged, doc_ids, remaining, added, versions=None):
    # Multi-repo IDs depend on the original repository order, not filesystem order.
    if path.is_dir():
        repos = dict.fromkeys(n['properties'].get('source_project') for i, n in merged.items() if i not in doc_ids)
        files = {f.stem: f for f in path.glob('*.json') if f.is_file() and not f.is_symlink()}
        if not repos or set(files) != repos.keys():
            raise ValueError('code/ 仓库集合与融合图不一致')
    else:
        repos, files = [None], {None: path}
    used = set()
    for repo in repos:
        part, edges, _ = graph(files[repo], versions, side='shard' if repo else 'code')
        offset = max(used | part.keys(), default=0) + 1
        ids = {i: offset + j if i in used else i for j, i in enumerate(part)}
        for i, node in part.items():
            other = merged.get(ids[i])
            p = node['properties']
            if repo:
                p['source_project'] = repo
                if p.get('path'):
                    p['path'] = (Path(repo) / p['path']).as_posix()
            if (not other or ids[i] in doc_ids or node['labels'] != other['labels']
                    or p != other['properties']):
                raise ValueError(f'代码图与融合图不匹配：{files[repo].name} #{i}')
        used.update(ids.values())
        remaining.subtract(edge_key(e, ids) for e in edges if e['type'] in CODE)
        del part, edges
    for (a, b, kind, *_), count in remaining.items():
        if not count:
            continue
        if kind != 'SHARES_FIELD' or count < 0 or a not in used or b not in used:
            raise ValueError(f'三图关系不一致：{kind} #{a} → #{b}')
    if len(used) + len(doc_ids) != len(merged) or remaining.total() != added:
        raise ValueError('三图节点或分析所用关系不一致，请使用同一批产物')


def rejected(p):
    return p.get('review_status') in {'denied', 'rejected'}


def pending(p):
    return p.get('review_status') in {'pending', 'unreviewed'} or p.get('depends_on_unreviewed_edge')


def read_graphs(code, prd, merged, versions=None):
    nodes, edges, meta = graph(merged, versions, side='merged')
    remaining = Counter(edge_key(e) for e in edges if e['type'] in CODE | SEMANTIC)
    doc_ids = check_docs(prd, nodes, meta, remaining, versions)
    check_code(code, nodes, doc_ids, remaining, meta.get('added_relations', {}).get('SHARES_FIELD', 0), versions)
    for edge in edges:
        if edge['type'] not in CROSS:
            continue
        a, b, p = edge['from_id'], edge['to_id'], edge.get('properties', {})
        if (a not in doc_ids or not CALLABLE.intersection(nodes[b]['labels'])
                or p.get('prd_node_id', a) != a or p.get('code_node_id', b) != b):
            raise ValueError('跨图关系必须从需求指向对应方法')
    return dict(nodes=list(nodes.values()), relationships=edges), doc_ids
