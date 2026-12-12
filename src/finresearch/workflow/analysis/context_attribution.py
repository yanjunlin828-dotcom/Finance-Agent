"""P4 explicit speaker/type declarations over program-owned actual source scope.

Source publisher is not the quoted speaker. No prefix/file-name inference, new
evidence, model call, financial threshold or semantic certification is provided.
"""
from finresearch.contracts.context_analysis import FindingAttribution, FindingAttributionSelection
from finresearch.contracts.context_quality_v2 import SourceRange
from finresearch.contracts.metrics import stable_sha256
from finresearch.workflow.evidence.context_evidence import ref_key, _slice, quote_ranges

VERSION = 'context_finding_attribution_1'
SCHEMA_KEY = 'x-finding-attribution-contract'
KINDS = {'DISCLOSURE': 'DISCLOSURE', 'PERIOD_END_BALANCE': 'PERIOD_END_BALANCE',
    'AGE_DISTRIBUTION': 'DISCLOSURE', 'PERIOD_FLOW': 'DISCLOSURE',
    'COMPANY_EXPLANATION': 'COMPANY_EXPLANATION', 'AUDIT_BACKGROUND': 'AUDIT_PROCEDURE',
    'AUDIT_PROCEDURE': 'AUDIT_PROCEDURE', 'AUDIT_OPINION': 'AUDIT_PROCEDURE',
    'REGISTERED_CALCULATION': 'DETERMINISTIC_CALCULATION',
    'MECHANISM_HYPOTHESIS': 'MECHANISM_HYPOTHESIS', 'UNCLASSIFIED': 'DISCLOSURE'}


def derive_attribution(selection, sources, claim_class, *, source_basis='ADOPTED_DISCLOSURE'):
    """Sources must be program-resolved metadata; declarations remain MODEL_SELF."""
    selected = FindingAttributionSelection.model_validate(selection)
    issuers = tuple(sorted({s['issuer'] for s in sources})) or ('UNKNOWN',)
    return FindingAttribution(**selected.model_dump(mode='json'),
        source_issuer=issuers[0] if len(issuers) == 1 else 'MIXED', source_issuers=issuers,
        source_scope_sha256=stable_sha256(sources), claim_class=claim_class,
        source_basis=source_basis if sources else 'NO_RESOLVED_SOURCE')


def resolve_attribution(packet, projection, response, uses, boundary):
    """Resolve only adopted disclosure sources or registered numeric dependencies."""
    from finresearch.workflow.evidence.context_adoption import candidate_view, closure
    view = candidate_view(packet, response)
    reached = closure(view, (boundary['finding_ref'],))
    finding = view[ref_key(boundary['finding_ref'])]
    units = {q['quote_id']: q for q in packet['quote_units']}
    sources = {}
    for use in uses:
        use = use.model_dump(mode='json') if hasattr(use, 'model_dump') else use
        if ((use['company_id'], use['item_id']) != (boundary['company_id'], boundary['item_id'])
                or ref_key(use['finding_ref']) not in reached):
            continue
        regions = [r for q in use['quote_ids'] for r in quote_ranges(packet, units[q])]
        regions.extend(projection['payload']['source_slices'][s]['origin'] for s in use['source_slice_ids'])
        for region in regions:
            source = _slice(packet, region).model_dump(mode='json', exclude={'text'})
            sources[stable_sha256(source)] = source
    # Numeric calculations have independently verified raw input dependencies;
    # they do not require an artificial text EvidenceUse to acquire an issuer.
    source_basis = 'ADOPTED_DISCLOSURE'
    if not sources and any(p['kind'] == 'CALCULATION' for p in reached.values()):
        source_basis = 'REGISTERED_NUMERIC_DEPENDENCIES'
        sources.update((stable_sha256(source), source) for source in _numeric_sources(packet, reached))
    raw = boundary['attribution']
    selected = {k:raw[k] for k in ('attributed_speaker','fact_type')}
    return derive_attribution(selected, [sources[k] for k in sorted(sources)],
                              finding.get('claim_class', 'DESCRIPTIVE_RELATION'), source_basis=source_basis)


def numeric_source_attribution(packet, record):
    """The original verified observation/calculation domain, not a model label."""
    from finresearch.contracts.context_analysis import NumericSourceAttribution
    reached = _number_scope(packet, record)
    kind = record['payload']['kind']
    if kind not in {'OBSERVATION', 'CALCULATION'}:
        raise ValueError('Number attribution requires an observation or calculation')
    sources = _numeric_sources(packet, reached)
    if not sources:
        raise ValueError('Verified number has no resolved raw source domain')
    issuers = tuple(sorted({s['issuer'] for s in sources})) or ('UNKNOWN',)
    return NumericSourceAttribution(source_kind=kind,
        fact_type='VERIFIED_OBSERVATION' if kind == 'OBSERVATION' else 'REGISTERED_CALCULATION',
        source_basis='REGISTERED_OBSERVATION_DEPENDENCIES' if kind == 'OBSERVATION' else 'REGISTERED_NUMERIC_DEPENDENCIES',
        source_issuer=issuers[0] if len(issuers) == 1 else 'MIXED', source_issuers=issuers,
        source_scope_sha256=stable_sha256(sources))


def _number_scope(packet, record):
    from finresearch.workflow.analysis.context_fulfillment import accepted_closure
    records = {ref_key(r['ref']): r for r in packet['records']}
    reached = accepted_closure((record['ref'],), records)
    if (record['lifecycle'] != 'CURRENT' or record['validation'] == 'REJECTED'
            or reached[ref_key(record['ref'])]['payload'] != record['payload']):
        raise ValueError('Number source is not the actual current accepted packet record')
    return {key: r['payload'] for key, r in reached.items()}


def numeric_source_slices(packet, record):
    """Exact registered numeric ancestry, without complete-quote certification."""
    from finresearch.contracts.context_quality_v2 import SourceSlice
    return tuple(SourceSlice.model_validate(s) for s in
                 _numeric_sources(packet, _number_scope(packet, record), include_text=True))


def _numeric_sources(packet, reached, *, include_text=False):
    """Shared source-domain projection for P4 findings and C5 number slots."""
    sources = {}
    for key, payload in reached.items():
        if payload['kind'] != 'EVIDENCE':
            continue
        statement = payload.get('statement')
        if statement and not include_text:
            source = {'issuer': 'UNKNOWN', 'provider': statement['provider'],
                      'response_sha256': statement['response_sha256'], 'json_pointer': statement['json_pointer'],
                      'company_id': statement['company_id'], 'version_date': statement['version_date']}
            sources[stable_sha256(source)] = source
        for index, loc in enumerate(payload['locators']):
            region = SourceRange(source_ref={'record_id': key[0], 'version': key[1], 'kind': key[2]},
                locator_index=index, start=0, end=len(loc['text']),
                **{k: loc[k] for k in ('document_id', 'document_sha256', 'snapshot_id', 'pdf_page')})
            source = _slice(packet, region)
            metadata = source.model_dump(mode='json', exclude={'text'})
            sources[stable_sha256(metadata)] = source.model_dump(mode='json') if include_text else metadata
    return [sources[k] for k in sorted(sources)]


def attribution_errors(boundary, finding, expected):
    """Finite structural constraints; speaker/content truth still needs review."""
    attribution = boundary.attribution
    errors = []
    if attribution != expected:
        errors.append('attribution differs from actual adopted source metadata or claim class')
    kind, speaker = attribution.fact_type, attribution.attributed_speaker
    issuers = set(attribution.source_issuers)
    if boundary.fact_kind != KINDS[kind]:
        errors.append('coarse fact kind differs from the declared financial fact type')
    numeric = finding.get('phenomenon_type') == 'NUMERIC'
    if numeric != (kind == 'REGISTERED_CALCULATION'):
        errors.append('registered calculation and disclosure/attribution types cannot be exchanged')
    if kind == 'REGISTERED_CALCULATION' and speaker != 'NOT_APPLICABLE':
        errors.append('program calculation is not an attributed external statement')
    if kind.startswith('AUDIT_') and (speaker != 'AUDITOR' or 'AUDITOR' not in issuers):
        errors.append('audit background/procedure/opinion requires actual auditor source and explicit speaker')
    if kind == 'COMPANY_EXPLANATION' and speaker != 'COMPANY':
        errors.append('company explanation must retain its company speaker')
    if (kind == 'COMPANY_EXPLANATION' or kind.startswith('AUDIT_')) and attribution.source_basis != 'ADOPTED_DISCLOSURE':
        errors.append('external explanation/audit attribution requires actual adopted disclosure, not numeric ancestry')
    if speaker == 'AUDITOR' and 'AUDITOR' not in issuers:
        errors.append('unknown/company source cannot be promoted to an auditor speaker')
    claim = attribution.claim_class
    if claim == 'ATTRIBUTED_EXPLANATION' and kind != 'COMPANY_EXPLANATION':
        errors.append('attributed claim must retain its company-explanation fact type')
    if (claim == 'MECHANISM_HYPOTHESIS') != (kind == 'MECHANISM_HYPOTHESIS'):
        errors.append('mechanism hypothesis cannot masquerade as a disclosure or audit conclusion')
    if (kind in {'COMPANY_EXPLANATION','MECHANISM_HYPOTHESIS'} or kind.startswith('AUDIT_')
            or 'UNKNOWN' in issuers or len(issuers) > 1 or speaker in {'UNKNOWN','MIXED'}) and not boundary.unknowns:
        errors.append('attribution/source uncertainty must retain an explicit unknown boundary')
    return errors
