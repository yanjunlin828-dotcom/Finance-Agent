"""P3 physical fact-facet combinations over actual projected source handles.

No body text is copied, no conditional rule is evaluated, and no finding is
adopted here. The existing coordinate/lock-aware union remains authoritative.
"""
from finresearch.contracts.context_quality_v2 import EvidenceRegistry, SourceSlice
from finresearch.contracts.metrics import stable_sha256
from finresearch.workflow.evidence.context_evidence import (
    _active, _cells, _covered, _registry, _required, _slice, _union, quote_ranges, ref_key)

VERSION = 'context-fact-catalog-1'
SCHEMA_KEY = 'x-evidence-catalog-contract'


def _metadata(source):
    """Exact origin/physical coordinates and source metadata, without content."""
    data = source.model_dump(mode='json', exclude={'text'})
    text = source.text
    line, column = source.line_start, source.column_start
    data['line_end'] = line + text.count('\n')
    data['column_end'] = len(text.rsplit('\n', 1)[-1]) if '\n' in text else column + len(text)
    return data


def build_catalog(packet, registry, manifest, source_slices, *, activated=None):
    """One deterministic delivered union per explicit frozen alternative.

    An individual member need only contribute real characters; COVERED refers
    to the whole union, never to every member separately. Same wording under a
    different document/snapshot/page/issuer/year cannot fill a reference range.
    """
    registry = EvidenceRegistry.model_validate(registry)
    lookup = _registry(registry, packet=packet)
    activated = activated or {}
    keys = {r.company_id + ':' + r.item_id for r in registry.requirements}
    if not set(activated) <= keys:
        raise ValueError('Fact catalog activation outside frozen company/items')
    units = {q['quote_id']: q for q in packet['quote_units']}
    if len(units) != len(packet['quote_units']):
        raise ValueError('Duplicate fact catalog quote identity')
    delivered = {ref_key(r) for r in manifest['record_refs']}
    entries, cells = {}, {}

    def add(kind, identifier, parts):
        if any(ref_key(s.origin.source_ref) not in delivered for s in parts):
            raise ValueError('Fact catalog source record was not projected')
        handle = kind + ':' + identifier
        entries[handle] = {'source_kind': kind, 'source_id': identifier,
                           'ranges': [_metadata(s) for s in parts]}
        cells[handle] = _union(_cells(s) for s in parts)

    for identifier in sorted(manifest['anchor_quote_ids']):
        if identifier not in units or units[identifier]['completeness'] != 'COMPLETE':
            raise ValueError('Fact catalog quote is not a current eligible anchor')
        add('QUOTE', identifier, [_slice(packet, r) for r in quote_ranges(packet, units[identifier])])
    if set(source_slices) != set(manifest['source_slice_ids']):
        raise ValueError('Fact catalog slices differ from actual projected manifest')
    for identifier, value in sorted(source_slices.items()):
        source = SourceSlice.model_validate(value)
        if source != _slice(packet, source.origin):
            raise ValueError('Fact catalog slice differs from canonical source')
        add('SOURCE_SLICE', identifier, [source])

    used, items = set(), {}
    for requirement in registry.requirements:
        key = requirement.company_id + ':' + requirement.item_id
        # This is selection state only; P3 activation authority is separate.
        selected = {f.facet_id for f in _active(requirement, activated.get(key, ()))}
        facets = {}
        for facet in requirement.facets:
            alternatives = []
            for group in facet.alternatives:
                required = _required(packet, group, lookup)
                handles = sorted(h for h, actual in cells.items()
                    if all(r['company_id'] == requirement.company_id for r in entries[h]['ranges'])
                    and any(actual.get(p) == char for p, char in required.items()))
                actual = _union(cells[h] for h in handles)
                identity = {'company_id': requirement.company_id, 'item_id': requirement.item_id,
                            'facet_id': facet.facet_id, 'reference_ranges':
                                [_metadata(lookup[r.model_dump_json()]) for r in group]}
                alternatives.append({'combination_id': 'combination-' + stable_sha256(identity)[:24],
                    'reference_ranges': identity['reference_ranges'],
                    'source_handles': handles,
                    'range_state': 'UNKNOWN' if facet.boundary_authority == 'UNKNOWN' else
                                   'COVERED' if _covered(required, actual) else 'MISSING',
                    'missing_characters': sum(actual.get(p) != char for p, char in required.items())})
                used.update(handles)
            facets[facet.facet_id] = {'description': facet.description, 'scope_kind': facet.scope_kind,
                'boundary_authority': facet.boundary_authority,
                'selection_state': 'INCLUDED' if facet.facet_id in selected else 'NOT_REQUESTED',
                'activation_condition': facet.activation_condition,
                'activation_state': 'NOT_EVALUATED_BY_CATALOG',
                'allowed_roles': ['WEAKEN', 'CONTRADICT', 'CONTEXT'] if facet.scope_kind == 'COUNTEREVIDENCE'
                                 else ['DESCRIBE', 'SUPPORT', 'WEAKEN', 'CONTRADICT', 'CONTEXT'],
                'alternatives': alternatives}
        items[key] = {'company_id': requirement.company_id, 'item_id': requirement.item_id,
                      'facets': facets}
    return {'contract_revision': VERSION,
        'input_revision': packet.get('input_revision', packet.get('final_revision')),
        'canonical_packet_sha256': stable_sha256(packet),
        'registry_sha256': stable_sha256(registry.model_dump(mode='json')),
        'manifest_sha256': stable_sha256(manifest), 'items': items,
        'sources': {h: entries[h] for h in sorted(used)},
        'reference_authority': 'FROZEN_RANGES_ARE_NOT_DELIVERED_SOURCES',
        'authority': 'STRUCTURAL_DELIVERED_UNIONS_NOT_FINDING_ADOPTION',
        'semantic_certification': False}
