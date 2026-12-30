"""Single-round evidence pool. No verification result participates in selection."""
from collections import Counter, defaultdict
from dataclasses import replace
import json

from . import dimension_recall as dim, gap_recall as gap, source_recall
from .candidate_ranking import FUNCTION, feature_hits
from .expansion import D, E
from .feature_expansion import expand_features
from .feature_mapping import citation, owner, relevance
from .graph import tokens
from .leads import from_path, test_target
from .models import UNKNOWN, Evidence, EvidenceType
from .recall import recalled


WEIGHTS = dict(function=.20, rule=.20, mechanism=.20, code=.15, fields=.10, path=.10, support=.05)
MAX_PATHS = 8
MAX_METHODS = 2048
SOURCE = tuple(f'S{i}' for i in range(1, 7))


def weights(source):
    active = {k: v for k, v in WEIGHTS.items() if source or k not in ('mechanism', 'code', 'fields')}
    return {k: v / sum(active.values()) for k, v in active.items()}


def _key(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False)


def _quality(path):
    trust = (.35 if path['unreviewed'] else 1.) * (.45 if path['inferred'] else 1.)
    for step in path['steps']:
        c = step.get('confidence')
        if type(c) in (int, float) and 0 <= c <= 1:
            trust = min(trust, c)
    return trust / (1 + .15 * (path['hops'] - 1))


class Pool:
    def __init__(self, g, profile):
        self.g, self.seed = g, profile['seed_id']
        self.roots = sorted(set(profile['anchors']))
        self.methods = defaultdict(lambda: defaultdict(dict))
        self.hits = Counter()
        self.sources = defaultdict(list)
        self.owners = {}
        self.rule_edges = profile.get('rule_edges')
        self.features = {self.feature(d)['id'] for root in self.roots
                         for d in profile.get('rule_ids', g.rules.get(root, ()))}

    def feature(self, doc):
        if doc not in self.owners:
            self.owners[doc] = citation(self.g, owner(self.g, doc)[0][-1])
        return self.owners[doc]

    def has_contract(self, j):
        return bool(self.methods.get(j, {}).keys() & {FUNCTION, 'F4', 'F5', 'F6', 'F2'})

    def offer(self, channel, path, context=None):
        g = self.g
        i = path['nodes'][-1]
        if i in self.roots or i not in g.methods or path['nodes'][0] not in self.roots:
            return
        path = dim.describe(g, path)
        self.hits[channel] += 1
        bucket = self.methods[i][channel]
        key = _key(path)
        if key not in bucket or (context and (not bucket[key][1] or _key(context) < _key(bucket[key][1]))):
            bucket[key] = (path, context)
        if len(bucket) > MAX_PATHS:
            worst = max(bucket, key=lambda k: (-_quality(bucket[k][0]), k))
            del bucket[worst]
            g.clipped['paths'] += 1

    def source(self, root, i, hits, lines):
        self.hits.update(hits.keys())
        self.sources[i].append(dict(seed=root, target=i, lines=lines, signals=hits))
        self.methods.setdefault(i, defaultdict(dict))

    def _rules(self, i, condition):
        rules = []
        for k, edge in self.g.bounded(i, self.g.citations.get(i, [])):
            doc = edge['from_id']
            p = edge.get('properties', {})
            if 'trigger_condition' in p and condition is not UNKNOWN and _key(p['trigger_condition']) != _key(condition):
                continue
            path = dim.describe(self.g, self.g.path([doc, i], [k]))
            rule = citation(self.g, doc)
            rule.update(scope=p.get('scope'), snapshot=self.g.nodes[doc]['properties'].get('snapshot'),
                        direct=edge['type'] == 'IMPLEMENTED_BY' and not path['unreviewed'] and
                        not path['inferred'] and bool(rule['text'].strip()) and p.get('confidence', 1) != 0)
            rules.append(dict(feature=self.feature(doc), rule=rule, relation=edge['type']))
        return sorted(rules, key=lambda c: (not c['rule']['direct'], c['rule']['id']))

    def _rows(self, i):
        routes = self.methods[i]
        paths, contexts, conditions = {}, [], {}
        for channel in sorted(routes):
            paths[channel] = []
            for key, (path, context) in sorted(routes[channel].items(), key=lambda v: (-_quality(v[1][0]), v[0])):
                paths[channel].append(path)
                if context:
                    contexts.append((path['steps'][-1], {k: v for k, v in context.items() if k != 'path'}))
                last = path['steps'][-1]
                if 'trigger_condition' in last:
                    conditions[_key(last['trigger_condition'])] = last['trigger_condition']
        for _, edge in self.g.bounded(i, self.g.citations.get(i, [])):
            if 'trigger_condition' in (link := edge.get('properties', {})):
                conditions[_key(link['trigger_condition'])] = link['trigger_condition']
        observations = sorted(self.sources.get(i, []), key=_key)
        g = self.g
        props = g.nodes[i]['properties']
        repo = props.get('source_project')
        if len(conditions) > MAX_PATHS:
            g.clipped['conditions'] += len(conditions) - MAX_PATHS
        for condition in ([conditions[k] for k in sorted(conditions)[:MAX_PATHS]] or [UNKNOWN]):
            rules = self._rules(i, condition)
            same = any(c['feature']['id'] in self.features and c['rule']['direct'] for c in rules)
            scoped = [c for step, c in contexts if 'trigger_condition' not in step or
                      _key(step['trigger_condition']) == _key(condition)]
            row = recalled(g, self.seed, dict(code_node_id=i, business_context=rules + scoped,
                           trigger_condition=condition, candidate_type='FUSION',
                           fusion=dict(snapshot=props.get('snapshot'), same_feature=same,
                                       observations=observations)))
            for channel, records in paths.items():
                subset = [p for p in records if 'trigger_condition' not in p['steps'][-1] or
                          _key(p['steps'][-1]['trigger_condition']) == _key(condition)]
                if subset:
                    row = row.merge_recall(recalled(g, self.seed, dict(code_node_id=i, trigger_condition=condition,
                                                                      graph_paths={channel: subset})))
            channels = sorted({s for obs in observations for s in obs['signals']})
            if not row.graph_paths and not observations:
                continue
            origins = {p['nodes'][0] for ps in row.graph_paths.values() for p in ps} | {s['seed'] for s in observations}
            cross = sorted(r for r in origins if repo and g.nodes[r]['properties'].get('source_project') not in (None, '', repo))
            if cross:
                self.hits['F7'] += 1
            evidence = tuple(Evidence(EvidenceType.SOURCE, source='source_recall', associated_node=i,
                             file_path=row.file_path, start_line=obs['lines'][0] if obs['lines'] else row.start_line,
                             content=obs, inferred=True) for obs in observations)
            yield replace(row, fusion=dict(row.fusion, cross_from=cross), evidence=row.evidence + evidence,
                          recall_channels=[*row.recall_channels, *channels,
                          *(['F7'] if cross else [])])

    def rows(self):
        def priority(i):
            channels = self.methods[i]
            return (not bool({'F1', 'F3', 'REVERSE_CALL_SHARED_UTIL'} & channels.keys()),
                    not self.has_contract(i), i not in self.sources, i)
        ids = sorted(self.methods, key=priority)
        if len(ids) > MAX_METHODS:
            self.g.clipped['methods'] += len(ids) - MAX_METHODS
        for i in ids[:MAX_METHODS]:
            yield from self._rows(i)


def score(g, row, query):
    channels = set(row.recall_channels)
    raw = dict.fromkeys(WEIGHTS, 0.)
    families, penalties, calls = set(), set(), set()
    direct = [c for c in row.business_context if c['rule'].get('direct')]
    direct_ids = {c['rule']['id'] for c in direct}
    linked = set()
    tests = {}
    for channel, paths in row.graph_paths.items():
        for path in paths:
            q = _quality(path)
            if path['unreviewed']:
                penalties.add('待审')
            if path['inferred']:
                penalties.add('推断')
            if path['hops'] > 1:
                penalties.add('间接')
            raw['path'] = max(raw['path'], q)
            tests[channel, len(tests)] = from_path(g, path)
            direction = dim.call_direction(path)
            strong = not path['unreviewed'] and not path['inferred'] and q > 0
            if direction and strong:
                calls.add(direction)
                families.add('call')
            if channel == 'F2' and any(s.get('type') in dim.IMPLEMENTATION | {'INHERITS'} for s in path['steps']):
                raw['function'] = max(raw['function'], .70 * q)
                if strong:
                    families.add('implementation')
            if channel in (FUNCTION, 'F4', 'F5', 'F6', 'TEXT:' + E):
                same_rule = channel == 'F4'
                raw['function'] = max(raw['function'], q * (1. if same_rule or row.fusion['same_feature'] else .75))
                if path['nodes'][-2] in direct_ids:
                    raw['rule'] = max(raw['rule'], q * (1. if same_rule else .75))
                    if strong:
                        linked.add(path['nodes'][-2])
            if channel in (D, 'TEXT:' + D) and any(s.get('type') in ('ACCEPTS', 'RETURNS', 'INSTANTIATES',
                                                                       'SHARES_FIELD') for s in path['steps']):
                raw['fields'] = max(raw['fields'], .6 * q)
                if strong:
                    families.add('entity')
            # Graph-gap channels: source-inferred hops already lowered q through ``_quality``.
            if channel == gap.TEXT_CALLER:
                calls.add('上游调用')
                families.add('call')
            elif channel == gap.DOWNSTREAM:
                calls.add('下游依赖')
                families.add('call')
            elif channel == gap.OUTLIER:
                raw['mechanism'] = max(raw['mechanism'], .8)
                families.add('outlier')
            elif channel in (gap.SIBLING, gap.SIBLING_CHILD):
                raw['function'] = max(raw['function'], .5 * q)
                families.add('sibling_call')
    signals = channels.intersection(SOURCE)
    if signals:
        families.add('source')
        raw['mechanism'] = max([0.] + [v for k, v in {'S2': .7, 'S4': 1., 'S5': .35, 'S6': .75}.items() if k in signals])
        raw['fields'] = max(raw['fields'], min(1., .55 * len(signals & {'S1', 'S2', 'S3'})))
        raw['code'] = max(relevance(g.methods[s['seed']]['features'], g.methods[row.code_node_id]['features'])
                          for s in row.fusion['observations'])
    # A name match and an unrelated target clause do not establish a shared business scope.
    if not calls and 'implementation' not in families:
        direct = [c for c in direct if c['rule']['id'] in linked or
                  len(query & tokens(c['rule']['text'])) >= 2]
    if direct:
        raw['rule'] = max(raw['rule'], max(.30 + .35 * relevance(query, tokens(c['rule']['text'])) for c in direct))
        families.add('prd')
    raw['support'] = min(1., max(0, len(families) - 1) / 2)
    actual = weights(g.source_root is not None)
    raw = {k: min(1., max(0., raw[k])) for k in actual}
    weighted = {k: v * actual[k] for k, v in raw.items()}
    total = round(sum(weighted.values()), 6)
    parts = dict(raw=raw, weights=actual, weighted=weighted, penalties=sorted(penalties), final=total,
                 families=sorted(families))
    independent = bool(direct) or 'outlier' in families or any(
        ('S4' in s and s & {'S1', 'S2', 'S3'}) or ('S6' in s and s & {'S1', 'S3'})
        for s in (obs['signals'].keys() for obs in row.fusion['observations'])
    )
    test = test_target(g, row.code_node_id, tests)
    features = sorted({c['feature']['id'] for c in direct})
    return replace(row, score=total, score_components=parts, call_chain_regression=bool(calls and not test),
                   fusion=dict(row.fusion, calls=sorted(calls), independent=independent, test=test, features=features,
                               gap=sorted(set(row.graph_paths) & set(gap.CHANNELS))))


def _origin(row):
    if row.fusion['features']:
        return 'prd'
    if 'implementation' in row.score_components['families']:
        return 'implementation'
    if row.fusion['observations']:
        return 'source'
    return 'other'


def select(rows, project):
    selected, counts, seen = [], Counter(), set()
    eligible = [r for r in rows if not r.fusion['test'] and r.score_components['families']
                and (not r.call_chain_regression or r.fusion['independent'])]
    eligible.sort(key=lambda r: not (r.fusion['independent'] or 'implementation' in r.score_components['families']))
    for coverage in (True, False):
        for row in eligible:
            if len(selected) >= project.top_m:
                break
            if row.get('cross_id', row.candidate_id) in seen:
                continue
            features = row.fusion['features']
            key = min(features, key=lambda f: (counts[f], f), default=None)
            if key is not None and counts[key] >= project.methods_per_feature:
                continue
            if coverage and (key is None or counts[key] or row.score < .15):
                continue
            selected.append(row)
            counts[key] += 1
            seen.add(row.get('cross_id', row.candidate_id))
    # Reserve at most one competitive slot. Do not sacrifice a unique feature for a weak clue.
    if len(selected) == project.top_m and len(selected) > 1 and len({_origin(r) for r in selected}) == 1:
        origin = _origin(selected[0])
        alternatives = (r for r in eligible if _origin(r) not in (origin, 'other'))
        other = next(alternatives, None)
        covered = Counter(f for r in selected for f in r.fusion['features'])
        for last in reversed(selected):
            if not other or other.score < max(.15, .75 * last.score):
                continue
            if all(covered[f] > 1 for f in last.fusion['features']):
                seen.remove(last.get('cross_id', last.candidate_id))
                seen.add(other.get('cross_id', other.candidate_id))
                break
    return [r for r in rows if r.get('cross_id', r.candidate_id) in seen]


def recall(g, seed, loc, profile, project, analyze):
    pool = Pool(g, profile)
    query = tokens(' '.join((seed.title, seed.description, profile['code_mechanism'])))
    routes = expand_features(g, loc['feature_mapping'], project)
    hits = feature_hits(g, routes, pool.roots, query, project)
    for _, _, context in dim.bounded(g, hits, 'business'):
        pool.offer(FUNCTION, context['path'], context)
    dim.collect(g, pool.roots, project, pool, text=not seed.confirmed_anchors, query=query)
    if g.source_root:
        source_recall.collect(g, pool.roots, pool, analyze)
    rows = sorted((score(g, row, query) for row in pool.rows()),
                  key=lambda r: (-r.score, r.code_node_id, r.candidate_id))
    return routes, pool.hits, rows


def rank(g, seed, loc, profile, project, analyze):
    routes, hits, rows = recall(g, seed, loc, profile, project, analyze)
    selected = select(rows, project)
    stats = dict(hits=dict(sorted(hits.items())), dimensions={k: hits[k] for k in dim.DIMENSIONS},
                 unique=len(rows), selected=len(selected), features=len({f for r in selected for f in r.fusion['features']}),
                 clipped=dict(sorted(g.clipped.items())), clipped_nodes=len(g.clipped_nodes))
    return dict(feature_routes=routes, candidates=selected, unique_recalled=len(rows), fusion=stats, pool=rows)
