"""Read-only triage for card reports lacking a complete expected/actual pair."""
from collections import defaultdict
from hashlib import sha256
from pathlib import Path
import re

from . import card_client, card_seed
from .analysis import locate, tokens, validate
from .evidence_policy import source_digest_gap
from .report import inline
from .revision import OID, Revision, business_source

MAX_COMMITS, MAX_PATHS = 12, 24


def _commits(activity, aliases):
    """Extract supported repository/commit pairs from one card's activity."""
    by_name = {alias: alias for alias in aliases}
    pairs, unsupported = set(), 0
    for key in ('codeReview', 'codeMerge'):
        rows = activity.get(key)
        for row in rows if isinstance(rows, list) else ():
            if not isinstance(row, dict):
                continue
            project = row.get('projectName')
            project = project.strip('/') if isinstance(project, str) else ''
            repo = by_name.get(project) or by_name.get(project.rsplit('/', 1)[-1])
            entries = row.get('gitCommits') if key == 'codeMerge' else [row]
            if not isinstance(entries, list):
                entries = []
            for entry in entries:
                commit = (entry.get('commitId') or entry.get('commit')) if isinstance(entry, dict) else entry
                if repo and isinstance(commit, str) and OID.fullmatch(commit):
                    pairs.add((repo, commit))
                elif commit:
                    unsupported += 1
    return sorted(pairs), unsupported


def commit_hints(g, source_root, context, revision=None):
    """Collect card-associated changed files and graph-aligned source methods.

    Args:
        g: Graph used only for its existing node and file digests.
        source_root: Parent directory of locally available repositories.
        context: Selected card identity used for the activity lookup.
        revision: Optional explicitly selected repository and commit.
    """
    by_path = defaultdict(list)
    for i in g.usable:
        path = g.methods[i]['path']
        if isinstance(path, str) and '/' in path:
            by_path[path].append(i)
    aligned, changes, gaps = set(), [], []
    if revision is not None:
        sources = [(revision.alias, revision.commit)]
    elif source_root is None:
        return aligned, changes, ['未指定源码仓库父目录，未查询代码关联或读取提交']
    else:
        try:
            activity = card_client.development(context['space'], context['sequence'])
        except ValueError as exc:
            return aligned, changes, [str(exc)]
        sources, unsupported = _commits(activity, {path.split('/', 1)[0] for path in by_path})
        if unsupported:
            gaps.append(f'{unsupported} 条关联记录缺少可与图谱映射的仓库或完整提交 ID')
        if not sources:
            return aligned, changes, gaps + ['未取得可定位到本地图谱仓库的关联提交']
    if len(sources) > MAX_COMMITS:
        return aligned, changes, gaps + [f'关联提交超过 {MAX_COMMITS} 个，未自动选取，请指定仓库和提交']
    for repo, commit in sources:
        item = dict(repository=repo, commit=commit, status='unavailable', files=[], aligned_files=[])
        changes.append(item)
        try:
            current = revision or Revision(source_root, repo, commit)
            paths = [path for path in current.changed_paths() if path in by_path]
        except (OSError, ValueError) as exc:
            item['reason'] = str(exc)
            continue
        if len(paths) > MAX_PATHS:
            item['reason'] = f'图内变更文件超过 {MAX_PATHS} 个，未自动选取'
            continue
        item.update(status='read', files=paths)
        for path in paths:
            try:
                digest = sha256(current.read(path)).hexdigest()
            except (OSError, ValueError):
                continue
            matches = {i for i in by_path[path] if not source_digest_gap(
                digest, g.nodes[i]['properties'], g.file_nodes.get(path, ()))}
            if matches:
                aligned.update(matches)
                item['aligned_files'].append(path)
        if paths and not item['aligned_files']:
            item['reason'] = '变更文件与图谱摘要无法对齐；仅列文件，不用它推断函数位置'
        elif not paths:
            item['reason'] = '业务变更文件未在本批图中命中'
    return aligned, changes, gaps


def _locations(g, data, aligned, pinned):
    """Rank entry points without using lines from an unaligned pinned change."""
    symptom = ' '.join((data['title'], data.get('description', '')))
    words = tokens(symptom)
    symbols = set(re.findall(r'[A-Za-z_$][\w$]*', symptom))
    doc_scores = {i: len(words & tokens(text)) for i, text in g.docs.items()}
    prd_candidates = {i: score for i, score in doc_scores.items() if score >= 3}
    rule_scores = defaultdict(int)
    for i, score in prd_candidates.items():
        for target, edge, confidence in g.cross.get(i, ()):
            if g.edges[edge]['type'] == 'IMPLEMENTED_BY' and target in g.usable and confidence:
                rule_scores[target] = max(rule_scores[target], min(score, 16))
    rows = []
    for i in g.usable:
        m = g.methods[i]
        if not isinstance(m['path'], str) or not business_file(m['path']):
            continue
        exact = m['name'] in symbols
        name_hit = len(words & tokens(m['name']))
        path_hit = len(words & tokens(m['path']))
        graph_hit = rule_scores[i]
        # A broad feature match outside the known change scope is easy to overread.
        # Do not transfer a path hit from a mismatched snapshot to its methods.
        if pinned and i not in aligned:
            continue
        if not (exact or name_hit >= 2 or path_hit >= 2 or graph_hit or i in aligned):
            continue
        score = 100 * exact + 4 * min(name_hit, 5) + min(path_hit, 6) + graph_hit + (20 if i in aligned else 0)
        reasons = []
        if exact or name_hit >= 2 or path_hit >= 2:
            reasons.append('与描述中的符号或词语匹配')
        if graph_hit:
            reasons.append('与相关 PRD 条款存在图谱关联')
        if i in aligned:
            reasons.append('位于已与图谱摘要对齐的关联变更文件；不证明方法本身被修改')
        rows.append((score, i, reasons))
    groups, seen = [], defaultdict(int)
    for _, i, reasons in sorted(rows, key=lambda row: (-row[0], g.methods[row[1]]['path'], row[1])):
        m = g.methods[i]
        if seen[m['path']] >= 2:
            continue
        seen[m['path']] += 1
        groups.append(dict(node_id=i, path=m['path'], method=m['signature'], line=m['start_line'], reasons=reasons))
        if len(groups) == 6:
            break
    hints, excerpts = [], set()
    for i in sorted(prd_candidates, key=lambda i: (-prd_candidates[i], i)):
        p = g.nodes[i]['properties']
        key = p.get('path'), p.get('start_line'), ' '.join(g.docs[i].split())
        if key not in excerpts:
            excerpts.add(key)
            hints.append(i)
        if len(hints) == 3:
            break
    return groups, hints


def business_file(path):
    """Return whether the relative path names a production source file."""
    return business_source(path) and not Path(path).is_absolute() and '..' not in Path(path).parts


def run(g, data, context, source_root, revision=None):
    """Write navigation hints for one sparse card, without verifying defects.

    Args:
        g: Loaded graph for the selected fusion artifact.
        data: Explicit facts extracted from the selected card.
        context: Card identity and field provenance.
        source_root: Optional local repository parent directory.
        revision: Optional exact repository commit for location alignment.
    """
    aligned, changes, gaps = commit_hints(g, source_root, context, revision)
    changed = {path for item in changes for path in item['files']}
    pinned = revision is not None or bool(changes)
    locations, hints = _locations(g, data, aligned, pinned)
    anchors = []
    if data.get('confirmed_anchors'):
        requested = locate(g, validate({'expected_behavior': None, 'actual_behavior': None} | data), data)['seed_order']
        anchors = [i for i in requested if not pinned or i in aligned]
        if len(anchors) != len(requested):
            gaps.append('部分用户指定位置未与关联提交摘要对齐，未输出其函数行号')
        locations = [dict(node_id=i, path=g.methods[i]['path'], method=g.methods[i]['signature'],
                          line=g.methods[i]['start_line'], reasons=['用户指定位置，未证明缺陷'])
                     for i in anchors]
    missing = card_seed.missing_behavior(data)
    lines = [f"# {inline(data['bug_id'])} 定位线索：{inline(data['title'])}", '',
             '仅做定位；未执行测试，未确认根因或新增 Bug。', '',
             '## 卡片报告（未复验）', '',
             f"- 标题：{inline(data['title'])}"]
    lines.extend('- ' + inline(line, 500) for line in data.get('description', '').splitlines()[:32])
    for key, label in card_seed.BEHAVIORS.items():
        if key in missing:
            lines.append(f'- {label}：未知（卡片未明确标注）')
        else:
            lines.append(f"- {label}：{inline(data[key], 500)}（{context['sources'][key]}，未复验）")
    lines += ['', '## 关联提交（仅作为变更线索，不代表修复）', '']
    for item in changes:
        lines.append(f"- {inline(item['repository'])} @ `{item['commit']}`"
                     + (f"：{inline(item['reason'])}" if 'reason' in item else ''))
        if item['files']:
            lines.append('  - 与图相交的变更文件：' + '、'.join(inline(p, 500) for p in item['files']))
        if item['aligned_files']:
            lines.append('  - 源码摘要对齐：' + '、'.join(inline(p, 500) for p in item['aligned_files']))
    lines.extend('- ' + inline(gap) for gap in gaps)
    lines += ['', '## 可能的代码入口', '']
    for row in locations:
        lines.append(f"- #{row['node_id']} {inline(row['method'])} {inline(row['path'], 500)}:{row['line']}"
                     + ' — ' + '；'.join(row['reasons']))
    if not locations:
        lines.append('- 提交中已列出候选文件，函数级定位待同版本图谱。' if changed
                     else '- 暂未定位到可信入口；请补充页面、模块或触发条件。')
    lines.extend('- ' + inline(note) for note in g.notes)
    lines += ['', '## 待核对的 PRD 条款（导航，不视为已确认预期）', '']
    for i in hints:
        p = g.nodes[i]['properties']
        lines.append(f"- #{i} {inline(p.get('path', '未知'))}:{p.get('start_line', '?')} {inline(g.docs[i], 300)}")
    if not hints:
        lines.append('- 未找到足够相关的条款。')
    lines += ['', '下一步：分别对照各现象的触发条件、适用 PRD 和实际输出；不要把同一个提交当作所有现象的解释。']
    summary = dict(anchors=anchors, mode='card_navigation',
                   localization='specified' if anchors else 'hypothesis' if locations else 'files_only' if changed else 'unresolved',
                   input_kind='issue', bug_id=data['bug_id'], missing_behavior=missing,
                   locations=locations, related_commits=changes, gaps=gaps, confirmed_bugs=0, tests_executed=False)
    return '\n'.join(lines) + '\n', summary
