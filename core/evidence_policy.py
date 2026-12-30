"""Evidence checks shared by the three-graph CLI and the fused-graph application."""

REVIEWED = ('approved', 'reviewed', 'confirmed')
CLAUSES = frozenset(('TextBlock', 'Rule', 'Requirement', 'Behavior', 'AcceptanceCase', 'Scenario', 'Case'))


def untrusted(props):
    """Return whether evidence metadata is missing approval or has unsafe flags."""
    return (props.get('review_status', 'approved') not in REVIEWED
            or any(props.get(key) for key in ('depends_on_unreviewed_edge', 'pending', 'pending_edge',
                                              'needs_review', 'inferred', 'simulated'))
            or props.get('extraction_method') in ('citation_heuristic', 'semantic_inference'))


def direct_citation_gap(kind, link, prd_id, code_id, prd, target):
    """Explain why a relation cannot serve as a direct business citation."""
    if kind != 'IMPLEMENTED_BY':
        return '测试覆盖或间接关系不能证明业务实现'
    if link.get('review_status') not in REVIEWED or any(untrusted(p) for p in (prd, target, link)):
        return '节点或直边为推断、待审或缺少明确审核'
    strategy = link.get('match_strategy')
    if (strategy not in ('MODEL_CITATION', 'LLM_SEMANTIC')
            or link.get('call_path', [code_id]) != [code_id] or link.get('prd_node_id', prd_id) != prd_id
            or link.get('code_node_id', code_id) != code_id):
        return '非目标直接语义引用或调用传播'
    text = prd.get('source_text')
    ev = link.get('evidence')
    if (not isinstance(text, str) or not text.strip() or not isinstance(ev, dict)
            or untrusted(ev) or ev.get('text') != text or ev.get('quote', text) != text):
        return '直边引文与 PRD 原文不一致'
    begin, end = prd.get('start_line'), prd.get('end_line', prd.get('start_line'))
    line = ev.get('prd_line', begin)
    if not all(type(k) is int for k in (begin, end, line)) or not 1 <= begin <= line <= end:
        return 'PRD 引用行无效'
    if strategy == 'MODEL_CITATION' and (
            'prd_line' not in ev or 'prd_node_id' not in link or 'code_node_id' not in link):
        return 'MODEL_CITATION 缺少节点编号或条款行号'
    return ''


def snapshot_matches(versions, prd, target, link, evidence, files):
    """Require declared and observed snapshot identifiers to agree."""
    sides = (('prd', (prd,)), ('code', (target, *files)))
    return (all(versioned(versions, side, *parts) for side, parts in sides)
            and same_snapshot(versions, prd, target, link, evidence, *files))


def versioned(versions, side, *parts):
    """Check whether a graph artifact declares a version for one evidence side."""
    stamped = versions.get('stamped', ())
    return 'merged' in stamped or side in stamped or any('snapshot' in p for p in parts)


def same_snapshot(versions, *parts):
    """Check that all available version stamps refer to the same snapshot."""
    stamps = list(versions.get('snapshots', ())) + [p['snapshot'] for p in parts if 'snapshot' in p]
    return bool(versions.get('merged_sha256') and stamps
                and all(isinstance(s, str) and s.strip() and s == stamps[0] for s in stamps))


def source_digest_gap(digest, target, files):
    """Explain why current source bytes cannot be matched to graph metadata."""
    if not isinstance(target, dict) or any(not isinstance(props, dict) for props in files):
        return '缺少可信的图中源码文件 SHA-256，方法位置匹配不代表版本一致'
    digests = [p['sha256'] for p in files if 'sha256' in p]
    if 'file_sha256' in target:
        digests.append(target['file_sha256'])
    if not digests or any(untrusted(p) for p in files):
        return '缺少可信的图中源码文件 SHA-256，方法位置匹配不代表版本一致'
    if any(value != digest for value in digests):
        return '本地文件与图中源码 SHA-256 不一致'
    return ''


def verified_root_key(repository, snapshot, fix_point):
    """Build the stable identity for a verified root cause."""
    return repository, snapshot, fix_point.strip()
