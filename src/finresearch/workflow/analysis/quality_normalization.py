"""Q5 exact CURRENT no-op normalization over a fully validated raw response.

Never approximate meaning or restore STALE. Original receipts remain immutable;
the complete canonical response and deterministic mapping are committed together.
"""
import copy
from finresearch.contracts.quality_v1 import AnalysisResponseQuality
from finresearch.workflow.projection.analysis_packets import ref_key


def normalize_analysis(packet, response: AnalysisResponseQuality) -> tuple[AnalysisResponseQuality, tuple[dict, ...]]:
    data = response.model_dump(mode='json')
    heads = {ref_key(r.ref): r for r in packet.records if r.lifecycle == 'CURRENT'}
    mapping = {}

    def rewrite(value):
        if isinstance(value, dict):
            if set(value) == {'record_id', 'version', 'kind'}:
                return copy.deepcopy(mapping.get((value['record_id'], value['version'], value['kind']), value))
            return {k: rewrite(v) for k, v in value.items()}
        if isinstance(value, list):
            return [rewrite(v) for v in value]
        return value

    while True:
        added = False
        for mutation in data['proposal']['mutations']:
            if mutation['operation'] != 'REVISE':
                continue
            target = mutation['target']; key = (target['record_id'], target['version'], target['kind'])
            current = heads.get(key)
            if current is None or rewrite(mutation['payload']) != current.payload.model_dump(mode='json'):
                continue
            mapping[(key[0], key[1] + 1, key[2])] = target
            mutation.update(operation='KEEP', payload=None)
            added = True
        if not added:
            break
    # Raw anchors were validated before this function. An inconsistent anchor
    # must never be silently deleted just because its mutation was a no-op.
    for field in ('numeric_claims', 'disclosure_claims'):
        data[field] = [claim for claim in data[field]
                       if (claim['phenomenon_ref']['record_id'], claim['phenomenon_ref']['version'], claim['phenomenon_ref']['kind']) not in mapping]
    entries = tuple({'from': {'record_id': k[0], 'version': k[1], 'kind': k[2]}, 'to': mapping[k]}
                    for k in sorted(mapping))
    return AnalysisResponseQuality.model_validate(rewrite(data)), entries


def structural_progress(commit: dict, previous: dict | None) -> dict:
    """Report observable outcome changes, never call version count content quality."""
    proposal = commit['evaluations']['proposal']
    cards = sum(m['operation'] != 'KEEP' for m in proposal['mutations'])
    fields = ('status', 'finding_refs', 'basis_refs', 'gap_refs', 'quote_ids')
    old = {(e['company_id'], e['item_id']): e for e in (previous or {}).get('evaluations', {}).get('answer_item_evaluations', [])}
    changed = sum(any(e.get(k) != old.get((e['company_id'], e['item_id']), {}).get(k) for k in fields)
                  for e in commit['evaluations']['answer_item_evaluations'])
    return {'changed_cards': cards, 'changed_item_bindings': changed,
            'normalized_noops': sum('from' in item for item in commit['accepted_analysis']['normalization_map']),
            'has_structural_progress': bool(cards or changed), 'semantic_certification': False}
