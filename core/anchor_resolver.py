"""Resolve user-supplied locations only against validated, indexed source."""
from pathlib import PurePosixPath


def _resolve(g, anchor):
    """Locate one confirmed anchor in the code graph."""
    repo, path = anchor.repository, anchor.file_path
    if repo and ('/' in repo or repo in {'.', '..'}):
        raise ValueError('repository 必须是单个仓库名')
    if path:
        rel = PurePosixPath(path)
        if rel.is_absolute() or '..' in rel.parts:
            raise ValueError('file_path 须为仓库相对路径')
        path = str(rel)
    start, end = anchor.start_line, anchor.end_line or anchor.start_line
    if end is not None and (start is None or end < start):
        raise ValueError('缺陷代码行范围无效')
    if anchor.code_node_id is None and not (path and (start or anchor.method_name or (anchor.snippet and g.source_root))):
        raise ValueError('请提供 code_node_id 或 file_path 和行号、方法名、代码片段之一')
    snippet = [s.strip() for s in anchor.snippet.splitlines()] if anchor.snippet else []
    matches = []
    for i, m in g.methods.items():
        if anchor.code_node_id is not None and i != anchor.code_node_id:
            continue
        project = g.nodes[i]['properties'].get('source_project') or m['path'].partition('/')[0]
        if repo and repo != project:
            continue
        if path and m['path'] != path and not (repo and m['path'] == f'{repo}/{path}'):
            continue
        signature = f"{m['name']}({','.join(m['param_types'])})"
        if anchor.method_name and anchor.method_name not in (m['name'], m['signature'], signature):
            continue
        if g.source_root is None:
            if not start or m['start_line'] <= start <= end <= m['end_line']:
                matches.append((i, []))
            continue
        lines = m['lines']
        if start and (start not in lines or end not in lines):
            continue
        spans = [(start, end)]
        if snippet:
            spans = [(n, n + len(snippet) - 1) for n in lines
                     if (not start or start <= n <= end - len(snippet) + 1)
                     and all(lines.get(n + k) == s for k, s in enumerate(snippet))]
        for lo, hi in spans:
            evidence = [n for n in m['evidence_lines'] if lo is None or lo <= n <= hi]
            if evidence:
                matches.append((i, evidence if lo else evidence[:1]))
    if len(matches) != 1:
        ids = [i for i, rows in matches[:8]]
        raise ValueError(f'缺陷位置匹配 {len(matches)} 处，需唯一定位。请核对版本、行号或指定 code_node_id。候选节点：{ids}')
    i, rows = matches[0]
    m = g.methods[i]
    if g.source_root:
        g.check(i, m['path'], rows)
    elif snippet:
        known = g.proofs[i]
        verified = any((not start or start <= n <= end - len(snippet) + 1)
                       and all(known.get(n + k) == s for k, s in enumerate(snippet)) for n in known)
        if not verified:
            if start and end - start + 1 == len(snippet) and all(start + k in known for k in range(len(snippet))):
                raise ValueError(f'#{i} 锚点片段与图中对应行冲突')
            g.notes.append(f'#{i} 仅核对位置，缺少连续行证据核验 snippet。')
    return dict(code_node_id=i, method_name=m['signature'], path=m['path'], evidence_lines=rows,
                root_cause_explanation=anchor.root_cause or '用户指定位置，未提供根因说明',
                score=1.0, trace_path=g.path([i], []), confirmed=True)


def resolve(g, seed):
    """Resolve confirmed anchors in the order supplied by the seed.

    Args:
        g: Graph containing the referenced code nodes.
        seed: Bug seed with user-confirmed anchors.
    """
    roots = [_resolve(g, a) for a in seed.confirmed_anchors]
    return dict(roots=roots, candidates=roots, rules={}, rank_status='USER_CONFIRMED',
                seed_order=[r['code_node_id'] for r in roots], concepts=[])
