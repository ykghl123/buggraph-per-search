"""Adapt selected paths to candidate evidence without changing graph or scoring data."""
from .inputs import pending
from .models import UNKNOWN, Candidate, Evidence, EvidenceType


def graph_evidence(g, channel, path):
    nodes, steps = path['nodes'], path['steps']
    inferred = any('inferred' in step or g.edges[step['edge_index']]['properties'].get(
        'extraction_method') in ('citation_heuristic', 'semantic_inference') for step in steps)
    unreviewed = path['unreviewed'] or any(pending(g.nodes[n]['properties']) for n in nodes)
    return Evidence(EvidenceType.GRAPH, source=channel, associated_node=nodes[-1],
                    graph_path=path, pending_review=bool(unreviewed), inferred=inferred or path.get('inferred', False))


def recalled(g, seed_id, row):
    i = row['code_node_id']
    method, props = g.methods[i], g.nodes[i]['properties']
    evidence = [graph_evidence(g, channel, path)
                for channel, paths in row.get('graph_paths', {}).items() for path in paths]
    contexts = row.get('business_context', [])
    rules = [c['rule'] for c in contexts]
    for doc in dict.fromkeys(rule['id'] for rule in rules):
        p = g.nodes[doc]['properties']
        if p.get('source_text'):
            evidence.append(Evidence(EvidenceType.PRD, source='prd_graph', associated_node=doc,
                                     file_path=p.get('path', UNKNOWN), start_line=p.get('start_line', UNKNOWN),
                                     end_line=p.get('end_line', UNKNOWN), content=p['source_text'],
                                     pending_review=bool(pending(p)), snapshot=p.get('snapshot', UNKNOWN)))
    if g.source_root and (comparison := row.get('write_comparison')):
        for line in comparison['lines']:
            evidence.append(Evidence(EvidenceType.SOURCE, source='literal_write', associated_node=i,
                                     file_path=method['path'], start_line=line, end_line=line,
                                     content=method['lines'][line], pending_review=bool(pending(props)),
                                     snapshot=props.get('snapshot', UNKNOWN)))
    return Candidate.from_dict(dict(row, seed_id=seed_id, round=1, method_name=method['signature'],
                                    repository=props.get('source_project', UNKNOWN), file_path=method['path'],
                                    start_line=method['start_line'], end_line=method['end_line'],
                                    declaration=method['declaration'], evidence=evidence, business_rules=rules,
                                    feature=contexts[0]['feature'] if contexts else UNKNOWN))
