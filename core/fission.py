"""Bounded breadth-first sessions. A static lead never enters the confirmed frontier."""
from collections import Counter, defaultdict, deque
from dataclasses import asdict, dataclass, field, replace
from types import SimpleNamespace

from . import dedup, fusion
from .feature_mapping import map_features
from .leads import fusion_groups
from .models import Classification, EvidenceLevel, ReportGroup, VerificationStatus
from .verification import verify_groups


@dataclass(frozen=True)
class Limits:
    """Bound the rounds and candidate counts of a fission session."""

    fission_rounds: int = 1
    fission_mode: str = 'confirmed'
    max_children: int = 3
    max_total_candidates: int = 60

    @classmethod
    def requested(cls, args):
        """Build fission limits from command-line options."""
        values = {k: getattr(args, k) for k in asdict(cls()) if hasattr(args, k)}
        if not values:
            return None  # no session options: preserve the phase-three API and report
        limits = cls(**values)
        if getattr(args, 'strategy', 'legacy') != 'fusion':
            raise ValueError('裂变参数仅支持 --strategy fusion')
        if limits.fission_mode not in ('confirmed', 'exploratory'):
            raise ValueError('--fission-mode 必须为 confirmed 或 exploratory')
        if type(limits.fission_rounds) is not int or not 1 <= limits.fission_rounds <= 3:
            raise ValueError('--fission-rounds 必须为 1 至 3')
        for value, flag in ((limits.max_children, '--max-children'),
                            (limits.max_total_candidates, '--max-total-candidates')):
            if type(value) is not int or value < 1:
                raise ValueError(flag + ' 必须为正整数')
        verify = getattr(args, 'verify', 'off')
        if limits.fission_mode == 'exploratory' and verify != 'static':
            raise ValueError('exploratory 需要 --verify static')
        if limits.fission_rounds > 1 and verify not in ('static', 'dynamic'):
            raise ValueError('多轮需要 --verify static 或 dynamic')
        return limits


def eligible(row, mode):
    """Decide whether a candidate can seed another round.

    Args:
        row: Candidate with verification and fusion evidence.
        mode: Selection policy for confirmed or exploratory expansion.
    """
    if row.fusion['test']:
        return False
    if mode == 'confirmed':
        return dedup.confirmed(row)
    if (mode != 'exploratory' or row.classification != Classification.LEAD or
            row.verification_status != VerificationStatus.STATIC_CHECKED or row.evidence_level != EvidenceLevel.E2 or
            row.report_group != ReportGroup.SAME_CLASS or not row.fusion['independent']):
        return False
    data = row.static_record.static_analysis
    findings = dedup.deviations(row)
    if not findings or data['gaps'] or any(c['status'] == 'CONFIRMED' or
            (c['status'] == 'POSSIBLE' and c['direction'] != '平行实现')
            for f in data['findings'] for c in f['checks']):
        return False
    if not all(f['expected'] and f['rule'] and (f.get('trigger') or f['rule']['kind']) for f in findings):
        return False
    # A direct, checked target citation alone does not establish a relation to the parent.
    paths = (p for routes in row.graph_paths.values() for p in routes)
    grounded = any(not p['unreviewed'] and not p['inferred'] and fusion._quality(p) > 0
                   and any(s.get('type') != 'CALLS' for s in p['steps']) for p in paths)
    mechanism = any('S4' in o['signals'] and {'S1', 'S2', 'S3'} & o['signals'].keys()
                    for o in row.fusion['observations'])
    return grounded or mechanism


def child_profile(g, row, project):
    """Build a child seed, location and profile from observed deviations.

    Args:
        g: Graph linking methods to documented rules.
        row: Candidate selected for expansion.
        project: Project context used for feature mapping.
    """
    i = row.code_node_id
    findings = dedup.deviations(row)
    docs = sorted({f['doc'] for f in findings})
    edges = {f['edge'] for f in findings}
    trigger = row.get('trigger_condition', [f.get('trigger') for f in findings])
    mechanism = row.get('error_mechanism', [f['rule'] for f in findings])
    expected = [g.docs[d] for d in docs]
    root = dict(code_node_id=i, method_name=g.methods[i]['signature'], evidence_lines=[], root_cause_explanation='')
    loc = dict(roots=[root], seed_order=[i], rules={})
    seed = SimpleNamespace(title=root['method_name'], description=dedup.canonical([expected, trigger]),
                           expected_behavior=expected, confirmed_anchors=[i])
    map_features(g, loc, seed, project)
    loc['feature_mapping'] = [
        m for m in loc['feature_mapping']
        if (steps := m['path'].get('steps')) and steps[0].get('edge_index') in edges
    ]
    loc['rules'] = {d: g.docs[d] for d in docs}
    profile = dict(anchors=[i], seed_id=row.cross_id, code_mechanism=dedup.canonical(mechanism),
                   rule_ids=docs, rule_edges=edges, preconditions=trigger, business_invariant=expected)
    return seed, loc, profile


@dataclass
class FissionRound:
    """Record one round's inputs, decisions and remaining budget."""

    number: int
    inputs: dict = field(default_factory=dict)
    new: list = field(default_factory=list)
    duplicates: list = field(default_factory=list)
    excluded: list = field(default_factory=list)
    links: list = field(default_factory=list)
    verification: dict = field(default_factory=dict)
    attribution: dict = field(default_factory=dict)
    clipped: dict = field(default_factory=dict)
    selected: int = 0
    recalled: int = 0
    remaining: int = 0


def _fair(rows):
    """Order candidates for fair selection across groups."""
    queues = defaultdict(deque)
    for r in rows:
        for parent in r.parent_ids:
            queues[parent].append(r)
    seen = set()
    while queues:
        for key in list(queues):
            q = queues[key]
            while q and q[0].cross_id in seen:
                q.popleft()
            if not q:
                del queues[key]
                continue
            row = q.popleft()
            seen.add(row.cross_id)
            yield row


class FissionSession:
    """Coordinate candidate expansion and deduplication across rounds."""

    def __init__(self, g, project, limits, versions, analyze, snapshot, runtime=None):
        self.runtime = runtime
        self.g, self.project, self.limits = g, project, limits
        self.versions, self.analyze = versions, analyze
        self.snapshot = snapshot
        self.rows, self.selected, self.rounds = {}, [], []
        self.roots, self.routes, self.expanded = [], [], set()
        self.hits, self.recalled = Counter(), set()

    def _collect(self, turn, frontier):
        """Gather candidate proposals from the current frontier."""
        union = {}
        for seed, loc, profile in frontier:
            parent = profile['seed_id']
            anchors = profile['anchors']
            docs = profile.get('rule_ids', sorted({d for j in anchors for d in self.g.rules.get(j, ())}))
            turn.inputs[parent] = dict(anchors=anchors, rules=docs,
                                       features=sorted({m['feature']['id'] for m in loc['feature_mapping']}))
            if 'preconditions' in profile:
                turn.inputs[parent]['condition'] = profile['preconditions']
                turn.inputs[parent]['mechanism'] = profile['code_mechanism']
            routes, hits, rows = fusion.recall(self.g, seed, loc, profile, self.project, self.analyze)
            if turn.number == 1:
                self.routes = routes
            self.hits.update(hits)
            for raw in rows:
                different = (self.condition is not None and 'trigger_condition' in raw and
                             dedup.canonical(raw.trigger_condition) != self.condition)
                if raw.code_node_id in self.original and not different:
                    turn.links.append((parent, self.seed_id, 'cycle'))
                    turn.duplicates.append(self.seed_id)
                    continue
                key = dedup.identity(raw, self.snapshot)
                row = replace(raw, cross_id=key, parent_id=parent, parent_ids=[parent], round=turn.number,
                              fusion=dict(raw.fusion, exploratory=self.limits.fission_mode == 'exploratory'))
                self.recalled.add(key)
                if key in self.rows:
                    self.rows[key] = dedup.merge(self.rows[key], row)
                    turn.duplicates.append(key)
                    turn.links.append((parent, key, 'seen'))
                elif key in union:
                    turn.duplicates.append(key)
                    old = union[key]
                    union[key] = dedup.merge(row, old) if row.score > old.score else dedup.merge(old, row)
                else:
                    union[key] = row
        turn.recalled = len(union)
        return list(_fair(sorted(union.values(), key=lambda r: (-r.score, r.code_node_id, r.cross_id))))

    def _admit(self, turn, pool):
        """Select candidates from the pool within the remaining budget."""
        remaining = self.limits.max_total_candidates - len(self.rows)
        project = replace(self.project, top_m=min(remaining, self.project.top_m))
        chosen = fusion.select(pool, project)
        ids = {r.cross_id for r in chosen}
        ranked = dict(candidates=chosen, pool=pool)
        groups = fusion_groups(self.g, ranked)
        allowed = set(ids)
        supplemental = {r.cross_id for items in groups.values() for _, _, r in items} - ids
        for row in pool:
            if row.cross_id in supplemental and len(allowed) < remaining:
                allowed.add(row.cross_id)
        turn.clipped['global'] = len(ids) + len(supplemental) - len(allowed)
        turn.clipped['selection'] = len(pool) - len(ids) - len(supplemental)
        groups = {k: [item for item in items if item[2].cross_id in allowed] for k, items in groups.items()}
        contexts = {}
        for r in pool:
            if r.cross_id not in allowed:
                continue
            parents = [turn.inputs[p] for p in r.parent_ids]
            contexts[r.cross_id] = dict(target=r.cross_id, snapshot=self.snapshot, parents=r.parent_ids,
                                        anchors=sorted({j for p in parents for j in p['anchors']}),
                                        rules=sorted({j for p in parents for j in p['rules']}))
            turn.links.extend((p, r.cross_id, 'new') for p in r.parent_ids)
        if self.versions is not None and allowed:
            verify_groups(self.g, [], ranked, groups, self.versions, analyze=self.analyze, contexts=contexts)
            if self.runtime:
                self.runtime.apply(ranked, groups)
        current = {r.cross_id: r for items in groups.values() for _, _, r in items}
        for raw in pool:
            if raw.cross_id not in current:
                continue
            row = current[raw.cross_id]
            key = row.cross_id
            self.rows[key] = row
            turn.new.append(key)
            turn.verification[key] = [row.verification_status.value, row.evidence_level.value, row.classification.value]
            if row.classification == Classification.CONTROL:
                turn.excluded.append(key)
        self.selected.extend(r.cross_id for r in chosen)
        turn.selected = len(chosen)
        turn.remaining = self.limits.max_total_candidates - len(self.rows)
        self.roots = dedup.group_roots(self.rows.values(), self.g)
        turn.attribution = {k: root.root_cause_id for root in self.roots for k in root.affected_candidates if k in current}

    def _next(self, turn):
        """Choose child seeds and determine whether expansion should stop."""
        if not turn.remaining:
            return [], 'global_budget'
        if not turn.new:
            return [], 'all_processed' if turn.duplicates else 'no_new_candidates'
        if turn.number == self.limits.fission_rounds:
            return [], 'max_rounds'
        if len(turn.excluded) == len(turn.new):
            return [], 'all_excluded'
        mode = self.limits.fission_mode
        children = []
        for key in turn.new:
            row = self.rows[key]
            if not eligible(row, mode):
                continue
            token = turn.attribution[key] if mode == 'confirmed' else key
            if token not in self.expanded:
                self.expanded.add(token)
                children.append(row)
        if not children:
            blocked = all(self.rows[k].verification_status == VerificationStatus.BLOCKED for k in turn.new)
            return [], 'insufficient_evidence' if blocked else 'no_eligible_seed'
        turn.clipped['children'] = max(0, len(children) - self.limits.max_children)
        return children[:self.limits.max_children], None

    def discover(self, rows, scope):
        """Start expansion from discovery results within the seed budget.

        Args:
            rows: Initial discovery candidates.
            scope: Discovery limits and statistics updated during selection.
        """
        self.seed_id, self.original, self.condition = 'discover', [], None
        self.rows = {r.cross_id: r for r in rows}
        self.selected.extend(self.rows)
        self.recalled.update(self.rows)
        self.roots = dedup.group_roots(rows, self.g)
        initial = FissionRound(0, new=list(self.rows), remaining=self.limits.max_total_candidates - len(rows),
            excluded=[r.cross_id for r in rows if r.classification == Classification.CONTROL],
            attribution={k: root.root_cause_id for root in self.roots for k in root.affected_candidates})
        children, stop = self._next(initial)
        maximum = scope.limits['max_discovery_seeds']
        scope.stats['clipped']['seeds'] = initial.clipped.get('children', 0) + max(0, len(children) - maximum)
        children = children[:maximum]
        scope.stats['seeds'] = len(children)
        return self._result(stop) if stop else self._run(None, children)

    def run(self, seed, loc, profile):
        """Start expansion from a single bug and its resolved anchors.

        Args:
            seed: Original bug description.
            loc: Resolved code locations and rule mappings.
            profile: Seed identity, anchors and optional trigger condition.
        """
        self.seed_id, self.original = profile['seed_id'], profile['anchors']
        self.condition = dedup.canonical(profile['trigger_condition']) if 'trigger_condition' in profile else None
        if not self.original:
            return self._result('unresolved_anchor')
        return self._run([(seed, loc, profile)], [])

    def _run(self, initial, children):
        """Advance successive frontiers until a stopping condition is met."""
        for number in range(1, self.limits.fission_rounds + 1):
            before = self.g.clipped.copy() if number > 1 else Counter()
            nodes = self.g.clipped_nodes.copy() if number > 1 else set()
            frontier = initial if number == 1 and initial else [child_profile(self.g, r, self.project) for r in children]
            turn = FissionRound(number)
            self.rounds.append(turn)
            pool = self._collect(turn, frontier)
            self._admit(turn, pool)
            turn.clipped.update(self.g.clipped - before, nodes=len(self.g.clipped_nodes - nodes))
            children, stop = self._next(turn)
            if stop:
                break
        return self._result(stop)

    def _result(self, stop):
        """Summarize the session and its stopping reason."""
        selected = [self.rows[k] for k in self.selected]
        stats = dict(hits=dict(sorted(self.hits.items())), dimensions={k: self.hits[k] for k in fusion.dim.DIMENSIONS},
                     unique=len(self.recalled), selected=len(selected), features=len({f for r in selected for f in r.fusion['features']}),
                     clipped=dict(self.g.clipped), clipped_nodes=len(self.g.clipped_nodes))
        ranked = dict(candidates=selected, pool=list(self.rows.values()), unique_recalled=len(self.recalled),
                      feature_routes=self.routes, fusion=stats)
        groups = fusion_groups(self.g, ranked)
        mode = self.limits.fission_mode
        entries = [r.cross_id for items in groups.values() for _, _, r in items]
        independent = sum(r.attribution_status == dedup.Attribution.CONFIRMED_INDEPENDENT for r in self.roots)
        ranked['fission'] = dict(seed=self.seed_id, mode=mode, limits=asdict(self.limits), top_m=self.project.top_m,
            snapshot=self.snapshot, duplicate_hits=sum(len(t.duplicates) for t in self.rounds),
            duplicate_entries=len(entries) - len(set(entries)),
            rounds=[asdict(turn) for turn in self.rounds], used=len(self.rows), stop=stop,
            methods={k: r.code_node_id for k, r in self.rows.items()}, roots=[asdict(r) for r in self.roots],
            root_groups=len(self.roots), confirmed_independent=independent,
            confirmed_bugs=independent if mode == 'confirmed' else 0,
            formal_rounds=len(self.rounds) if mode == 'confirmed' else 0)
        return ranked, groups
