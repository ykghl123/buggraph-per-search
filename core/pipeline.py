"""Run the local bugsearch pipeline without creating intermediate artifacts."""
from dataclasses import dataclass

from functools import cache

from . import blind, card_navigation, card_seed, dedup, discovery, fission, fusion, recheck, scope, source_analysis
from . import plan as plan_format
from .analysis import describe, locate, text_rules, validate
from .business_relations import enrich
from .candidate_ranking import rank
from .expansion import expand
from .feature_mapping import map_features
from .graph import Graph
from .inputs import load, read_graphs
from .leads import fusion_groups, group
from .report import report, conclusions
from .revision import Revision
from .verification import verify_groups


@dataclass(frozen=True)
class Options:
    feature_limit: int = 10
    feature_depth: int = 2
    call_depth: int = 3
    methods_per_feature: int = 5
    top_m: int = 20
    business_relations: bool = True
    exclude_unreviewed: bool = True
    pending_feature_hints: bool = True


def run(args, *, return_groups=False):
    limits = fission.Limits.requested(args)
    area = scope.requested(args)
    verify = getattr(args, 'verify', 'off')
    card = getattr(args, 'issue_card', None)
    is_blind = getattr(args, 'blind', False)
    repo = getattr(args, 'revision_repo', None)
    commit = getattr(args, 'revision', None)
    if (repo is None) != (commit is None):
        raise ValueError('--revision-repo 和 --revision 必须一起提供')
    if is_blind and commit is not None:
        raise ValueError('盲测与历史回放是两个独立流程，不可混用')
    if (is_blind or commit is not None) and (area or limits or verify == 'dynamic'):
        raise ValueError('盲测与历史回放只允许单个种子和静态定位，不能主动发现、多轮或动态复验')
    if commit is not None and args.source_root is None:
        raise ValueError('历史回放需要 --source-root 指定各仓库的父目录')
    card_context = {}
    if card:
        data, status = card_seed.load_seed(card, getattr(args, 'seed_supplement', None),
                                          blind=is_blind, context=card_context)
        if status:
            summary = dict(input_kind='issue', **status)
            return (None, summary, {}) if return_groups else (None, summary)
    else:
        data = None if area else load(args.bug)
    sparse = card and not is_blind and bool(card_seed.missing_behavior(data))
    if sparse and (verify == 'dynamic' or limits):
        raise ValueError('卡片预期或实际不完整，只能先定位；请补齐后再进行多轮或动态复验')
    runtime = recheck.requested(args)
    if is_blind:
        blind.validate_input(data)
        seed = validate({'expected_behavior': None, 'actual_behavior': None} | data)
    elif not sparse:
        seed = None if area else validate(data)
    project = Options(args.feature_limit, args.feature_depth, args.call_depth,
                      args.methods_per_feature, args.top_m)
    versions = {} if verify in ('static', 'dynamic') else None
    batch = {} if (limits or area or is_blind or commit is not None) and versions is None else versions
    if is_blind or commit is not None:
        batch['fingerprints'] = {}
    raw, ids = read_graphs(args.code, args.prd, args.merged, batch)
    fused = getattr(args, 'strategy', 'legacy') == 'fusion'
    revision = Revision(args.source_root, repo, commit) if commit is not None else None
    graph_root = None if sparse else args.source_root
    g = Graph(raw, ids, graph_root, fusion=fused or bool(area), scope=area,
              revision=None if sparse else revision, blind=is_blind)
    if sparse:
        content, summary = card_navigation.run(g, data, card_context, args.source_root, revision)
        return (content, summary, {}) if return_groups else (content, summary)
    if is_blind:
        loc = locate(g, seed, data)
        if args.source_root is not None:
            g.load_blind_sources(loc['seed_order'][:3])
        prediction = blind.predict(g, loc, data, batch, static=verify == 'static')
        summary = dict(mode='blind', localization='hypothesis' if loc['seed_order'] else 'unresolved',
                       confirmed_bugs=0, predicted_locations=len(prediction['predictions']))
        return (prediction, summary, {}) if return_groups else (prediction, summary)
    if revision:
        g.notes.append(f'历史静态回放：{revision.alias} @ {revision.commit}；仅核对指定提交，不代表已实测。')
        g.notes.append(f'融合图摘要：{batch["merged_sha256"]}')

    @cache
    def analyze(i):
        return source_analysis.analyze(g.methods[i])

    if area:
        loc, profile = {}, dict(anchors=[])
    else:
        loc = locate(g, seed, data)
        profile = describe(loc, data)
        profile['seed_id'] = data['bug_id']
    anchors = profile['anchors']
    added, hints = [], []
    ranked = dict(candidates=[], unique_recalled=0, feature_routes=[], stats={})
    if anchors:
        added = enrich(raw)
        g.add_business_relations(added, offset=len(raw['relationships']))
        del raw
        map_features(g, loc, seed, project)
        if any(not g.rules.get(i) for i in anchors):
            hints = text_rules(g, data)
    if anchors and not limits:
        ranked = (fusion.rank(g, seed, loc, profile, project, analyze) if fused else
                  rank(g, seed, loc, profile, project))
        if not fused and not seed.confirmed_anchors:
            # Also run the original text-seed channels, keeping their score scale separate.
            extra = expand(g, loc, profile, project.top_m)
            positions = {r.code_node_id: r for r in ranked['candidates']}
            for row in extra['candidates']:
                i = row.code_node_id
                if i in positions:
                    positions[i] = positions[i].merge_recall(row)
                elif len(positions) < project.top_m:
                    positions[i] = row
            ranked['candidates'] = list(positions.values())
            ranked['text_recalled'] = extra['unique_recalled']
    if limits:
        session = fission.FissionSession(g, project, limits, versions, analyze, batch['merged_sha256'], runtime)
    if area:
        total = limits.max_total_candidates if limits else area.limits['max_findings']
        initial = discovery.find(g, area, analyze, versions, batch['merged_sha256'], total)
        ranked.update(candidates=initial, pool=initial, unique_recalled=len(initial))
        groups = fusion_groups(g, ranked)
        if runtime:
            runtime.apply(ranked, groups)
        area.stats.update(seeds=0, traversal=dict(g.clipped))
        if limits:
            ranked, groups = session.discover(ranked['candidates'], area)
        ranked['discovery'] = area.stats
        if not limits:
            fused = False  # no seed ranking took place
    elif limits:
        if 'trigger_condition' in data:
            profile['trigger_condition'] = data['trigger_condition']
        ranked, groups = session.run(seed, loc, profile)
    else:
        groups = (fusion_groups(g, ranked) if fused and anchors else
                  group(g, anchors, ranked, project, seed_id=data['bug_id']))
        if versions is not None:
            verify_groups(g, anchors, ranked, groups, versions, analyze=analyze)
        if runtime:
            runtime.apply(ranked, groups)
    rows = [r for group_rows in groups.values() for _, _, r in group_rows]
    if fused:
        stats = ranked.setdefault('fusion', {})
        stats.update(regression=sum(r.call_chain_regression for r in rows),
                     overlap=[r.code_node_id for r in rows if r.call_chain_regression and
                              r.report_group.value == '同类缺陷候选'],
                     verified_static=sum(bool(r.verification_history) for r in rows),
                     excluded=sum(r.classification.value == 'CONTROL' for r in rows))
    if runtime:
        ranked['dynamic'] = runtime.stats
    if area or versions is not None or limits:
        roots = (session.roots if limits else dedup.group_roots(rows, g))
        ranked['conclusions'] = conclusions(rows, roots, verify)
        ranked['roots'] = roots
    plan = None
    if getattr(args, 'format', 'legacy') == 'plan' and anchors and not (area or limits or runtime or revision):
        plan = plan_format.build(g, data, loc, profile, hints, ranked, groups, len(added),
                                 strategy='fusion' if fused else 'legacy', verify=verify)
        content = plan_format.render(plan, limit=args.limit)
    else:
        content = report(g, data, loc, profile, hints, ranked, groups, len(added), args.limit)
    summary = dict(anchors=anchors, mode='source' if g.source_root else 'graph',
                   format='plan' if plan else 'legacy',
                   localization='unresolved' if not anchors else 'specified' if seed.confirmed_anchors else 'hypothesis',
                   counts={k: len(v) for k, v in groups.items()},
                   feature_ids=[m['feature']['id'] for m in loc.get('feature_mapping', [])],
                   added_relations=len(added), recalled=ranked['unique_recalled'],
                   shortlist=[(r.code_node_id, r.get('score')) for r in ranked['candidates']])
    if area:
        summary.update(localization='discover', feature_ids=sorted({f for r in rows for f in r.fusion['features']}))
    if card:
        summary.update(input_kind='issue', bug_id=data['bug_id'])
    if revision:
        summary.update(replay=dict(repository=repo, commit=commit, graphs=batch['fingerprints'],
                                   tests_executed=False, confirmed_bugs=0))
    # Legacy static verification annotates the report, not the ranking JSON.
    if area or fused or runtime or limits:
        for name in ('conclusions', 'dynamic', 'discovery'):
            if name in ranked:
                summary[name] = ranked[name]
    if fused:
        summary.update(strategy='fusion', fusion=stats)
    if limits:
        summary['fission'] = ranked['fission']
    if plan:
        summary['plan'] = plan  # skill.py writes it to plan.json and drops it from stdout
    if return_groups:
        return content, summary, groups
    return content, summary
