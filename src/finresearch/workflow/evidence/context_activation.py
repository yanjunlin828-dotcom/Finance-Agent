"""Pure typed activation: frozen definitions != current predicate results.

No keyword/LLM condition interpreter, database write, fetching, registration,
stop, budget change or claim of financial/semantic correctness occurs here.
"""
from finresearch.contracts.context_activation import (
    ReviewedFacetRule, FacetActivationDefinition, FacetActivationPlan,
    FacetActivationResult, FacetActivationSnapshot, ActivationFinding)
from finresearch.contracts.context_quality_v2 import EvidenceRegistry
from finresearch.contracts.metrics import stable_sha256
from finresearch.workflow.evidence.context_evidence import _registry, ref_key

DEFINITIONS = 'context_activation_definitions_1'
SNAPSHOT = 'context_activation_snapshot_1'
POLICY = 'context-activation-policy-1'
SCHEMA_KEY = 'x-activation-evaluation-contract'
# Same conservative C4 obligation states, also used by generation guidance.
FULL_ANSWER_STATES = frozenset({'ACTIVE', 'UNKNOWN', 'PENDING_RECHECK'})


def reviewed_rules_from_declarations(company, declarations):
    """Trusted C2 caller supplies optional facet.activation_rule objects.

    Ownership comes only from the containing reviewed declaration/facet. Rule
    payloads cannot override it, and null/malformed payloads are not defaults.
    Raw declarations remain frozen in the original company authority row.
    """
    rules = []
    for declaration in declarations:
        if declaration['company_id'] != company:
            raise ValueError('Activation declaration belongs to another company')
        for facet in declaration.get('facets', ()):
            if 'activation_rule' not in facet:
                continue
            value = facet['activation_rule']
            if not isinstance(value, dict) or {'company_id', 'item_id', 'facet_id'} & set(value):
                raise ValueError('Activation rule must retain its containing declaration owner')
            rules.append(ReviewedFacetRule.model_validate({**value, 'company_id': company,
                'item_id': declaration['item_id'], 'facet_id': facet['facet_id']}))
    return tuple(rules)


def build_plan(packet, registry, reviewed_rules=(), *, material_scope=None):
    """Derive mandatory/unknown definitions, consume only explicit reviews.

    Absence of an optional typed rule is UNKNOWN, including an optional facet
    whose old activation_condition is null. It is never a proven false rule.
    The caller must later freeze this plan in the original requirement authority.
    """
    registry = EvidenceRegistry.model_validate(registry)
    _registry(registry, packet=packet)
    expected = {(c, i['item_id']) for i in packet['spec']['answer_items'] for c in i['company_ids']
                if packet.get('company_id', c) == c}
    if {(r.company_id, r.item_id) for r in registry.requirements} != expected:
        raise ValueError('Activation registry differs from applicable company/items')
    deferred = material_scope.deferred_item_ids if material_scope is not None else set()
    if any(r.facets or r.required_calculation_slots for r in registry.requirements if r.item_id in deferred):
        raise ValueError('Deferred requirements cannot freeze facet activation or calculation rules')
    if any(not r.confirmed for r in registry.requirements if r.item_id not in deferred):
        raise ValueError('Unconfirmed requirements cannot freeze activation rules')
    rules = {}
    for value in reviewed_rules:
        rule = ReviewedFacetRule.model_validate(value)
        key = rule.company_id, rule.item_id, rule.facet_id
        if key in rules:
            raise ValueError('Duplicate reviewed activation rule')
        rules[key] = rule
    definitions = []
    for requirement in registry.requirements:
        for facet in requirement.facets:
            key = requirement.company_id, requirement.item_id, facet.facet_id
            rule = rules.pop(key, None)
            if rule is not None and facet.mandatory:
                raise ValueError('A reviewed optional rule cannot override a mandatory facet')
            if rule is not None and rule.authority not in {requirement.authority, facet.boundary_authority}:
                raise ValueError('Activation review authority differs from its frozen requirement')
            definitions.append(FacetActivationDefinition(company_id=key[0], item_id=key[1], facet_id=key[2],
                mandatory=facet.mandatory, activation_condition=facet.activation_condition,
                trigger='ALWAYS' if facet.mandatory else rule.trigger if rule else 'UNRESOLVED',
                claim_classes=tuple(sorted(rule.claim_classes)) if rule else (),
                authority='FROZEN_MANDATORY' if facet.mandatory else rule.authority if rule else 'UNRESOLVED_FROZEN_DECLARATION',
                review_basis_sha256=rule.review_basis_sha256 if rule else None))
    if rules:
        raise ValueError('Activation rule outside frozen company/item/facet scope')
    definitions.sort(key=lambda d: (d.company_id, d.item_id, d.facet_id))
    return FacetActivationPlan(spec_sha256=stable_sha256(packet['spec']), goal_sha256=registry.goal_sha256,
        source_lock_sha256=packet['source_lock_sha256'],
        registry_sha256=stable_sha256(registry.model_dump(mode='json')), definitions=tuple(definitions))


def validate_plan(plan, packet, registry):
    plan = FacetActivationPlan.model_validate(plan)
    registry = EvidenceRegistry.model_validate(registry)
    # Rebuild only from the explicit definitions' original review metadata;
    # this does not infer a rule from a model result or a natural-language text.
    rules = [ReviewedFacetRule(company_id=d.company_id, item_id=d.item_id, facet_id=d.facet_id,
        trigger=d.trigger, claim_classes=d.claim_classes, authority=d.authority,
        confirmed=True, review_basis_sha256=d.review_basis_sha256,
        explanation='Revalidate the already frozen typed activation definition')
        for d in plan.definitions if not d.mandatory and d.trigger != 'UNRESOLVED']
    if build_plan(packet, registry, rules) != plan:
        raise ValueError('Activation plan differs from its exact frozen goal, sources or definitions')
    return plan


def _observations(packet, response):
    observations = []
    if response is None:
        for row in packet['records']:
            payload = row['payload']
            if payload['kind'] != 'JUDGMENT' or row['lifecycle'] == 'WITHDRAWN':
                continue
            if row['lifecycle'] not in {'CURRENT', 'STALE'}:
                raise ValueError('Unknown finding lifecycle cannot prove an inactive condition')
            for item in payload['answer_item_ids']:
                observations.append({'company_id': payload['company_id'], 'item_id': item,
                    'finding_key': list(ref_key(row['ref'])), 'claim_class': payload['claim_class'],
                    'lifecycle': row['lifecycle']})
    else:
        from finresearch.workflow.evidence.context_adoption import candidate_view, closure
        view = candidate_view(packet, response)
        seen = set()
        for evaluation in response['answer_item_evaluations']:
            owner = evaluation['company_id'], evaluation['item_id']
            if owner in seen:
                raise ValueError('Duplicate item evaluation cannot create an activation view')
            seen.add(owner)
            for key, payload in closure(view, evaluation['finding_refs']).items():
                if payload['kind'] != 'JUDGMENT':
                    continue
                if payload['company_id'] != owner[0] or owner[1] not in payload['answer_item_ids']:
                    raise ValueError('Activation finding is outside its actual item owner')
                observations.append({'company_id': owner[0], 'item_id': owner[1],
                    'finding_key': list(key), 'claim_class': payload['claim_class'], 'lifecycle': 'CURRENT'})
    # Duplicate identities must not produce several contradictory observations.
    identities = [(r['company_id'], r['item_id'], tuple(r['finding_key'])) for r in observations]
    if len(set(identities)) != len(identities):
        raise ValueError('Duplicate activation finding identity')
    observations.sort(key=lambda r: (r['company_id'], r['item_id'], r['finding_key']))
    return [ActivationFinding.model_validate(r).model_dump(mode='json') for r in observations]


def evaluate(plan, packet, registry, *, response=None):
    """Bind current truth/unknown to exact packet revision and optional proposal.

    Packet STALE matches remain PENDING_RECHECK. A proposed accepted view is
    based only on actual item findings and their closure, not unused creations.
    Caller must still execute raw binding, domain, adoption and atomic gates.
    """
    plan = validate_plan(plan, packet, registry)
    expected = {(r.company_id, r.item_id) for r in EvidenceRegistry.model_validate(registry).requirements}
    if response is not None:
        evaluations = response['answer_item_evaluations']
        actual = [(e['company_id'], e['item_id']) for e in evaluations]
        if len(actual) != len(set(actual)) or set(actual) != expected:
            raise ValueError('Activation proposed view must retain every actual company/item evaluation')
    observations = _observations(packet, response)
    if any((r['company_id'], r['item_id']) not in expected for r in observations):
        raise ValueError('Activation observation outside actual company/item scope')
    results = _activation_results(plan.definitions, observations)
    return FacetActivationSnapshot(definitions_sha256=plan.digest, registry_sha256=plan.registry_sha256,
        input_revision=packet['input_revision'], canonical_packet_sha256=stable_sha256(packet),
        response_sha256=stable_sha256(response) if response is not None else None,
        finding_namespace='PACKET_HEADS' if response is None else 'ACCEPTED_RESPONSE',
        findings_sha256=stable_sha256(observations), results=tuple(results))


def _activation_results(definitions, observations):
    """The original local predicate rules, shared by full and explicit scopes."""
    results = []
    for definition in definitions:
        if definition.trigger == 'UNRESOLVED':
            state, reason, matching = 'UNKNOWN', 'NO_EXECUTABLE_REVIEWED_RULE', []
        elif definition.trigger == 'ALWAYS':
            state, reason, matching = 'ACTIVE', 'FROZEN_MANDATORY' if definition.mandatory else 'REVIEWED_ALWAYS', []
        else:
            matches = [r for r in observations if (r['company_id'], r['item_id']) ==
                       (definition.company_id, definition.item_id) and r['claim_class'] in definition.claim_classes]
            current = [r for r in matches if r['lifecycle'] == 'CURRENT']
            matching = current or matches
            state = 'ACTIVE' if current else 'PENDING_RECHECK' if matches else 'INACTIVE'
            reason = {'ACTIVE': 'CURRENT_JUDGMENT_CLASS', 'PENDING_RECHECK': 'STALE_JUDGMENT_REQUIRES_RECHECK',
                      'INACTIVE': 'NO_MATCHING_JUDGMENT_CLASS'}[state]
        results.append(FacetActivationResult(company_id=definition.company_id, item_id=definition.item_id,
            facet_id=definition.facet_id, trigger=definition.trigger, state=state,
            triggered_keys=tuple(tuple(r['finding_key']) for r in matching), reason=reason))
    return results


def item_scope_activation(projection, packet, registry, response, item_keys):
    """Same local predicates, full frozen definitions, no accepted snapshot.

    Other items are absent from this result, never relabelled INACTIVE.
    UNKNOWN and possible obligations of the selected items stay mandatory for
    a full answer just as in accept_activation.
    """
    prepared = projection['payload'].get('activation')
    if prepared is None:
        return None
    if prepared.get('policy') != POLICY:
        raise ValueError('Unknown reviewed activation policy')
    plan = validate_plan(prepared['definitions'], packet, registry)
    verify_snapshot(prepared['snapshot'], plan, packet, registry)
    keys = tuple(tuple(k) for k in item_keys)
    expected = {(r.company_id, r.item_id) for r in EvidenceRegistry.model_validate(registry).requirements}
    actual = [(e['company_id'], e['item_id']) for e in response['answer_item_evaluations']]
    if (not keys or len(set(keys)) != len(keys) or not set(keys) <= expected
            or len(actual) != len(set(actual)) or set(actual) != set(keys)):
        raise ValueError('Scoped activation requires exact actual item evaluations')
    observations = _observations(packet, response)
    results = _activation_results([d for d in plan.definitions if (d.company_id, d.item_id) in set(keys)], observations)
    return {'policy': POLICY, 'item_keys': keys,
        'scope_contract': 'scoped_item_activation_1', 'definitions_sha256': plan.digest,
        'results': [r.model_dump(mode='json') for r in results],
        'active_facets': _facet_map(results, {'ACTIVE'}),
        'required_for_full_answer': _facet_map(results, FULL_ANSWER_STATES),
        'authority': 'SCOPED_PREDICATES_NOT_ACCEPTED_SNAPSHOT', 'execution_allowed': False}


def verify_snapshot(snapshot, plan, packet, registry, *, response=None):
    if FacetActivationSnapshot.model_validate(snapshot) != evaluate(plan, packet, registry, response=response):
        raise ValueError('Activation snapshot is not the current recomputed predicate result')
    return True


def _facet_map(rows, states):
    result = {}
    for row in rows:
        key = row.company_id + ':' + row.item_id
        result.setdefault(key, [])
        if row.state in states:
            result[key].append(row.facet_id)
    return {k: sorted(v) for k, v in sorted(result.items())}


def prepare_activation(plan, packet, registry, *, activated=None):
    """Prepare possible ranges without declaring an optional condition true.

    UNKNOWN stays UNKNOWN. Its range remains a conservative full-answer guard,
    not a fabricated ACTIVE result. Existing byte envelopes still bound input.
    """
    plan = validate_plan(plan, packet, registry)
    snapshot = evaluate(plan, packet, registry)
    active = _facet_map(snapshot.results, {'ACTIVE'})
    if activated is not None and activated != active:
        raise ValueError('Reviewed activation cannot be supplied by a legacy activated list')
    prepared = {}
    for definition in plan.definitions:
        prepared.setdefault(definition.company_id + ':' + definition.item_id, []).append(definition.facet_id)
    return {'policy': POLICY, 'definitions': plan.model_dump(mode='json'),
        'snapshot': snapshot.model_dump(mode='json'), 'active_facets': active,
        'prepared_facets': {k: sorted(v) for k, v in sorted(prepared.items())}}


def accept_activation(projection, packet, registry, response):
    """Current accepted-view result, independently recomputed by C4 and CAS."""
    prepared = projection['payload'].get('activation')
    if prepared is None:
        return None
    if prepared.get('policy') != POLICY:
        raise ValueError('Unknown reviewed activation policy')
    plan = validate_plan(prepared['definitions'], packet, registry)
    verify_snapshot(prepared['snapshot'], plan, packet, registry)
    snapshot = evaluate(plan, packet, registry, response=response)
    return {'policy': POLICY, 'snapshot': snapshot.model_dump(mode='json'),
        'active_facets': _facet_map(snapshot.results, {'ACTIVE'}),
        # No UNKNOWN is relabeled ACTIVE/INACTIVE. A complete answer must cover
        # the unresolved possible requirement; otherwise remain explicitly limited.
        'required_for_full_answer': _facet_map(snapshot.results, FULL_ANSWER_STATES)}


def accepted_item_policy(projection, report, company, item):
    """Shared C5/fulfillment view of an already replay-verified C4 report.

    This is not independent receipt validation; callers must first replay C4.
    Audit keys remain in the accepted-response namespace through C5 rewriting.
    """
    prepared = projection['payload'].get('activation')
    if prepared is None:
        return None
    policy = report.get('activation')
    if policy is None or policy.get('policy') != POLICY:
        raise ValueError('Accepted C4 is missing its current activation policy')
    snapshot = FacetActivationSnapshot.model_validate(policy['snapshot'])
    plan = FacetActivationPlan.model_validate(prepared['definitions'])
    if (snapshot.definitions_sha256 != plan.digest or snapshot.registry_sha256 != plan.registry_sha256
            or snapshot.finding_namespace != 'ACCEPTED_RESPONSE'
            or snapshot.input_revision != projection['identity']['input_revision']
            or snapshot.canonical_packet_sha256 != projection['identity']['canonical_packet_sha256']
            or snapshot.response_sha256 != report['response_sha256']
            or policy['active_facets'] != _facet_map(snapshot.results, {'ACTIVE'})
            or policy['required_for_full_answer'] != _facet_map(snapshot.results, FULL_ANSWER_STATES)):
        raise ValueError('Accepted activation policy differs from the exact C4 view')
    key = company + ':' + item
    states = {r.facet_id: r.state for r in snapshot.results if (r.company_id, r.item_id) == (company, item)}
    return {'states': states, 'active': set(policy['active_facets'].get(key, ())),
            'required': set(policy['required_for_full_answer'].get(key, ()))}
