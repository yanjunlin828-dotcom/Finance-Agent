"""Verified finite input choices, without new execution or acceptance state.

The caller supplies the original C3 context. Every use rebuilds its catalog;
rehashing an edited catalog cannot make it authoritative. No prose is parsed
into facts, and missing selections do not acquire default evidence or actions.
"""
from finresearch.contracts.context_choices import ChoiceCatalog, ChoiceIntent
from finresearch.contracts.context_quality_v2 import EvidenceRegistry
from finresearch.contracts.metrics import stable_sha256
from finresearch.contracts.quality_v1 import AnalysisPacketQuality
from finresearch.workflow.projection.context_projection import validate_projection
from finresearch.workflow.evidence.context_requirements import bound_analysis_requirements
from finresearch.workflow.choices.context_choice_catalog import derive_catalog


def build_choice_catalog(context):
    """Rebuild choices after validating the entire, actual finished C3.

    The catalog itself binds only earlier ingredients. Its digest can therefore
    be included in a future message/schema without hashing that same message.
    Final projection validation remains mandatory at this public boundary.
    """
    packet = AnalysisPacketQuality.model_validate(context['canonical_packet'])
    raw = packet.model_dump(mode='json')
    registry = EvidenceRegistry.model_validate(context['registry'])
    bound = bound_analysis_requirements(packet, context)
    if bound is None:
        raise ValueError('Choice catalog requires the original reviewed requirement binding')
    projection = context['projection']
    validate_projection(projection, raw, registry.requirements, registry=registry)
    if projection['status'] != 'READY' or projection['identity']['role'] != 'ANALYSIS':
        raise ValueError('Choice catalog requires a deliverable analysis projection')
    expected = derive_catalog(raw, registry, projection, bound)
    if 'choice_catalog' in projection['payload'] and (
            projection.get('choice_binding') != bound.model_dump(mode='json')
            or projection['payload']['choice_catalog'] != expected.model_dump(mode='json')):
        raise ValueError('Choice catalog differs from the actual delivered requirement binding')
    return expected


def bind_choice_intent(context, catalog, intent):
    """Bind exactly selected input members. This is not a finding/commit API."""
    expected = build_choice_catalog(context)
    supplied = ChoiceCatalog.model_validate(catalog)
    if supplied != expected:
        raise ValueError('Choice catalog differs from the original verified projection')
    return _bind_verified_choices(expected, intent)


def _bind_verified_choices(expected, intent):
    """Internal to a compilation that has already rebuilt this exact catalog.

    No persistent cache: the public binder and each compiler invocation still
    verify their original C3 context afresh before reaching this helper.
    """
    intent = ChoiceIntent.model_validate(intent)
    if intent.catalog_sha256 != expected.digest:
        raise ValueError('Choice intent belongs to another catalog or input revision')
    selected_items, numbers, disclosures, actions = set(), [], [], []
    for item in intent.items:
        if item.item_id not in expected.items or item.item_id in selected_items:
            raise ValueError('Choice item is unknown or duplicated')
        selected_items.add(item.item_id)
        scope = expected.items[item.item_id]
        seen_numbers, seen_sources = set(), set()
        for number in item.numbers:
            identifier = number.calculation_choice_id
            if identifier not in expected.calculations or identifier in seen_numbers:
                raise ValueError('Calculation choice is unknown or duplicated')
            seen_numbers.add(identifier)
            choice = expected.calculations[identifier]
            ref = expected.references[choice.reference_choice_id]
            if (ref.lifecycle != 'CURRENT' or ref.validation == 'REJECTED'
                    or number.purpose == 'NUMERIC_FINDING' and not choice.can_anchor_number):
                raise ValueError('Calculation choice cannot be used as the selected current fact')
            numbers.append({'item_id': item.item_id, 'purpose': number.purpose,
                'choice_id': identifier, 'ref': ref.ref.model_dump(mode='json'), 'status': choice.status})
        for selected in item.disclosures:
            if selected.kind == 'GROUP':
                identifier = selected.group_choice_id
                if identifier not in expected.source_groups:
                    raise ValueError('Unknown source group choice')
                group = expected.source_groups[identifier]
                if group.item_id != item.item_id or not group.selectable_as_complete:
                    raise ValueError('Source group is outside this item or not fully selectable')
                facet_id, members = group.facet_id, group.source_choice_ids
                range_state = group.range_state
            else:
                identifier, facet_id = selected.source_choice_id, selected.facet_id
                members, range_state = (identifier,), 'NOT_ASSESSED'
                if identifier not in expected.sources or not expected.sources[identifier].selectable:
                    raise ValueError('Source choice is unknown, stale or not selectable')
                if facet_id is not None and (facet_id not in scope.facets
                        or identifier not in scope.facets[facet_id].source_choice_ids):
                    raise ValueError('Individual source has no registered contribution to this item facet')
            identity = (selected.kind, identifier, facet_id)
            if identity in seen_sources:
                raise ValueError('Duplicate explicit disclosure selection')
            seen_sources.add(identity)
            if facet_id is not None and selected.role not in scope.facets[facet_id].allowed_roles:
                raise ValueError('Disclosure role violates the frozen facet purpose')
            disclosures.append({'item_id': item.item_id, 'kind': selected.kind, 'choice_id': identifier,
                'facet_id': facet_id, 'role': selected.role, 'source_choice_ids': list(members),
                'range_state': range_state, 'adoption_state': 'NOT_ASSESSED'})
    seen_actions = set()
    for action in intent.card_actions:
        identifier = action.reference_choice_id
        if identifier not in expected.references or identifier in seen_actions:
            raise ValueError('Card action target is unknown or duplicated')
        seen_actions.add(identifier)
        choice = expected.references[identifier]
        if action.action not in choice.allowed_actions:
            raise ValueError('Card action is not allowed for this kind/lifecycle')
        actions.append({'choice_id': identifier, 'ref': choice.ref.model_dump(mode='json'),
                        'action': action.action, 'reason': action.reason,
                        'replacement_payload_still_required': action.action == 'REVISE'})
    return {'catalog_sha256': expected.digest, 'company_id': expected.company_id,
        'authority': 'SELECTION_MEMBERSHIP_ONLY_NOT_FINDINGS_OR_ADOPTION',
        'numbers': numbers, 'disclosures': disclosures, 'card_actions': actions,
        'unselected_item_ids': sorted(set(expected.items) - selected_items),
        'unreviewed_card_choice_ids': sorted(i for i, r in expected.references.items()
                                            if r.allowed_actions and i not in seen_actions),
        'semantic_certification': False, 'execution_allowed': False}


def purpose_selection_members(catalog, item_id, selected):
    """Role-neutral membership only; the compiler/C4 check actual purposes.

    No role is defaulted here. In particular, a complete group cannot become
    selectable by choosing a convenient role or dropping an illegal member.
    """
    if item_id not in catalog.items:
        raise ValueError('Unknown purpose adoption item')
    scope = catalog.items[item_id]
    if selected.kind == 'GROUP':
        group = catalog.source_groups.get(selected.group_choice_id)
        if group is None or group.item_id != item_id or not group.selectable_as_complete:
            raise ValueError('Purpose group is outside the item or not fully selectable')
        return {'item_id': item_id, 'kind': 'GROUP', 'choice_id': selected.group_choice_id,
            'facet_id': group.facet_id, 'source_choice_ids': list(group.source_choice_ids),
            'range_state': group.range_state, 'adoption_state': 'NOT_ASSESSED'}
    source = catalog.sources.get(selected.source_choice_id)
    facet_id = selected.facet_id
    if source is None or not source.selectable:
        raise ValueError('Purpose source is unknown, stale or not selectable')
    if facet_id is not None and (facet_id not in scope.facets or
            selected.source_choice_id not in scope.facets[facet_id].source_choice_ids):
        raise ValueError('Purpose source has no contribution to this item facet')
    return {'item_id': item_id, 'kind': 'SOURCE', 'choice_id': selected.source_choice_id,
        'facet_id': facet_id, 'source_choice_ids': [selected.source_choice_id],
        'range_state': 'NOT_ASSESSED', 'adoption_state': 'NOT_ASSESSED'}
