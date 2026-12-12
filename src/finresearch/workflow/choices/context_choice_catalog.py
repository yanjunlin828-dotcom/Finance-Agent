"""Choice derivation from pre-envelope C3 ingredients; no executor dependency.

Only the projection owner may supply these prepared components. Public use
validates the complete C3 before calling this pure derivation. No final schema,
message identity, delivery status, receipt or store is read here.
"""
import copy

from finresearch.contracts.context_choices import ChoiceCatalog, CATALOG, BOUNDARY_CATALOG
from finresearch.contracts.metrics import stable_sha256
from finresearch.workflow.evidence.context_evidence import (_slice, quote_ranges, ref_key, _cells, _union,
    _required, _covered, _registry, reviewed_source_cells)
from finresearch.workflow.choices.context_wire import selection_catalog


def derive_catalog(raw, registry, projection, bound, *, catalog_revision=None):
    """Internal pure derivation from verified *pre-envelope* C3 ingredients.

    No final identity/schema/messages/status is read. The caller owns preparing
    or validating those ingredients and the original C2 requirement binding;
    this helper grants neither delivery nor response-acceptance authority.
    """
    catalog_revision = catalog_revision or projection.get('requested_schema', {}).get('x-choice-catalog', CATALOG)
    if catalog_revision not in {CATALOG, BOUNDARY_CATALOG}:
        raise ValueError('Unknown choice catalog derivation version')
    strict_ranges = catalog_revision == BOUNDARY_CATALOG
    guide = projection['payload'].get('finding_construction')
    if guide is None:
        raise ValueError('Choice catalog requires its verified construction guide')
    binding = {'canonical_packet_sha256': stable_sha256(raw),
        'registry_sha256': stable_sha256(registry.model_dump(mode='json')),
        'manifest_sha256': stable_sha256(projection['manifest']),
        'construction_sha256': stable_sha256(guide),
        'fact_catalog_sha256': stable_sha256(projection['payload']['fact_catalog']),
        'requirement_binding_sha256': stable_sha256(bound.model_dump(mode='json')),
        'source_lock_sha256': raw['source_lock_sha256'], 'input_revision': raw['input_revision']}
    original = selection_catalog(raw, projection)
    records = {ref_key(r['ref']): r for r in raw['records']}
    refs, ids = {}, {}
    for index, ref in enumerate(sorted(original['record_refs'], key=ref_key)):
        record = records[ref_key(ref)]
        identifier = 'r' + str(index)
        ids[ref_key(ref)] = identifier
        actions = []
        if ref['kind'] in {'PHENOMENON', 'JUDGMENT', 'GAP'}:
            if ref in original['keep_targets']:
                actions.append('KEEP')
            if ref in original['update_targets']:
                actions.extend(('REVISE', 'WITHDRAW'))
        refs[identifier] = dict(ref=ref, lifecycle=record['lifecycle'],
                                validation=record['validation'], allowed_actions=actions)
    calculations = {}
    for identifier, entry in refs.items():
        record = records[ref_key(entry['ref'])]
        if entry['ref']['kind'] != 'CALCULATION':
            continue
        result = record['payload']['calculation']
        calculations[identifier] = {'reference_choice_id': identifier, 'slot': record['payload']['slot'],
            'status': result['status'], 'comparison_period': result['comparison_period'],
            'can_anchor_number': (entry['lifecycle'] == 'CURRENT' and entry['validation'] != 'REJECTED'
                                  and result['status'] == 'VALID' and result['company_id'] == raw['company_id'])}
    quotes = {q['quote_id']: q for q in raw['quote_units']}
    sources, source_cells = {}, {}

    def add_source(identifier, anchor, parts):
        source_cells[identifier] = _union(_cells(s) for s in parts)
        source_refs = {ref_key(s.origin.source_ref): s.origin.source_ref.model_dump(mode='json') for s in parts}
        if not set(source_refs) <= set(ids):
            raise ValueError('Choice source references a record outside the actual company delivery')
        years = sorted({s.fiscal_year for s in parts})
        reference_ids = [ids[k] for k in sorted(source_refs)]
        sources[identifier] = {'anchor': anchor, 'reference_choice_ids': reference_ids,
            'fiscal_years': years, 'issuers': sorted({s.issuer for s in parts}),
            'source_ranges_sha256': stable_sha256([s.model_dump(mode='json', exclude={'text'}) for s in parts]),
            'selectable': (len(years) == 1 and all(s.company_id == raw['company_id'] for s in parts)
                and all(refs[i]['lifecycle'] == 'CURRENT' and refs[i]['validation'] != 'REJECTED'
                        for i in reference_ids))}

    for identifier in projection['manifest']['anchor_quote_ids']:
        quote = quotes[identifier]
        if quote['completeness'] != 'COMPLETE':
            raise ValueError('Choice quote is not an actual complete anchor')
        add_source('QUOTE:' + identifier, {'quote_id': identifier},
                   [_slice(raw, r) for r in quote_ranges(raw, quote)])
    for identifier, value in projection['payload']['source_slices'].items():
        source = _slice(raw, value['origin'])
        if ''.join(projection['payload']['text_directory'][part['text_id']]['text'][part['start']:part['end']]
                   for part in value['parts']) != source.text:
            raise ValueError('Choice slice does not retain its exact canonical text')
        add_source('SOURCE_SLICE:' + identifier, {'source_slice_id': identifier}, [source])
    fact_catalog = projection['payload']['fact_catalog']
    lookup = _registry(registry, packet=raw)
    required_facets = {(r.item_id, f.facet_id): f for r in registry.requirements for f in r.facets}
    groups, items = {}, {}
    for item in guide['items']:
        item_id = item['item_id']
        requirement = next(r for r in registry.requirements
                           if r.company_id == raw['company_id'] and r.item_id == item_id)
        permitted = ({f.facet_id for f in requirement.facets}
                     if projection['payload'].get('activation') is not None else
                     {f['facet_id'] for f in item['facets'] if f['selection_state'] == 'INCLUDED'})
        allowed = reviewed_source_cells(raw, requirement, lookup, permitted_facets=permitted) if strict_ranges else None

        def legal(identifier):
            return (sources[identifier]['selectable'] and (not identifier.startswith('SOURCE_SLICE:')
                    or _covered(source_cells[identifier], allowed)))

        facets = {}
        for facet in item['facets']:
            group_ids = []
            original_facet = fact_catalog['items'][raw['company_id'] + ':' + item_id]['facets'][facet['facet_id']]
            required_facet = required_facets[item_id, facet['facet_id']]
            available_sources = set()
            for alternative_index, (alternative, original_group) in enumerate(zip(
                    facet['alternatives'], original_facet['alternatives'], strict=True)):
                members = [('QUOTE:' + a['quote_id']) if 'quote_id' in a
                           else ('SOURCE_SLICE:' + a['source_slice_id']) for a in alternative['covering_anchors']]
                if not set(members) <= set(sources):
                    raise ValueError('Choice group contains an undelivered source')
                handles = set(original_group['source_handles'])
                state = alternative['range_state']
                if strict_ranges:
                    handles = {s for s in handles if legal(s)}
                    required = _required(raw, required_facet.alternatives[alternative_index], lookup)
                    members = [s for s in members if s in handles]
                    actual = _union(source_cells[s] for s in members)
                    # Reuse already delivered legal narrow members. Never clip
                    # an adopted source or register new evidence at acceptance.
                    for identifier in sorted(handles, key=lambda s: (len(source_cells[s]), s)):
                        if _covered(required, actual):
                            break
                        if identifier not in members and any(actual.get(p) != c and source_cells[identifier].get(p) == c
                                                             for p, c in required.items()):
                            members.append(identifier)
                            actual.update(source_cells[identifier])
                    state = ('UNKNOWN' if required_facet.boundary_authority == 'UNKNOWN' else
                             'COVERED' if _covered(required, actual) else 'MISSING')
                available_sources.update(handles)
                value = {'item_id': item_id, 'facet_id': facet['facet_id'],
                    'combination_id': alternative['combination_id'],
                    'reference_ranges_sha256': stable_sha256(original_group['reference_ranges']),
                    'source_choice_ids': members, 'range_state': state,
                    'selectable_as_complete': (state == 'COVERED' and bool(members)
                                              and all(sources[s]['selectable'] for s in members))}
                group_id = 'g-' + stable_sha256({'binding': binding, 'choice': value})[:24]
                if group_id in groups:
                    raise ValueError('Duplicate choice group identity')
                groups[group_id] = value
                group_ids.append(group_id)
            required_cells = [_required(raw, group, lookup) for group in required_facet.alternatives]
            complete_sources = sorted(s for s in available_sources if sources[s]['selectable']
                and required_facet.boundary_authority != 'UNKNOWN'
                and any(_covered(required, source_cells[s]) for required in required_cells))
            complete_groups = [i for i in group_ids if groups[i]['selectable_as_complete']]
            state = ('COMPLETE' if complete_groups else 'UNKNOWN' if not group_ids or any(
                groups[i]['range_state'] == 'UNKNOWN' for i in group_ids) else 'PARTIAL' if available_sources else 'MISSING')
            facets[facet['facet_id']] = {'mandatory': facet['mandatory'], 'scope_kind': facet['scope_kind'],
                'selection_state': facet['selection_state'], 'activation_state': facet['activation_state'],
                'allowed_roles': facet['allowed_roles'], 'group_choice_ids': group_ids,
                'source_choice_ids': sorted(available_sources),
                'range_coverage': {'state': state, 'complete_group_choice_ids': complete_groups,
                    'complete_source_choice_ids': complete_sources,
                    'partial_source_choice_ids': sorted(available_sources - set(complete_sources))}}
        items[item_id] = {'parent_requirement_id': original['items'][item_id],
            'required_calculations': {r['slot']: [identifier for identifier, choice in calculations.items()
                if choice['slot'] == r['slot'] and choice['can_anchor_number']]
                for r in item['required_calculations']}, 'facets': facets}
    return ChoiceCatalog.model_validate(copy.deepcopy({'contract_revision': catalog_revision,
        'company_id': raw['company_id'], 'binding': binding,
        'references': refs, 'calculations': calculations, 'sources': sources, 'source_groups': groups, 'items': items}))

