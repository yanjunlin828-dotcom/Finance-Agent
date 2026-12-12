"""P2 binding of shape-validated selections to one frozen packet/projection.

No fetching, mutation, anchor synthesis, graph commit or adoption certification.
The returned local keys only describe this raw response's proposed versions.
"""
import copy

from pydantic import ValidationError
from finresearch.contracts.context_wire import ContextAnalysisWire

GENERATION = 'CONTEXT_ANALYSIS_GENERATION_3'


class WireShapeError(ValueError):
    def __init__(self, issues):
        self.issues = tuple(issues)
        super().__init__('INVALID_RAW_WIRE_SHAPE')


class WireBindingError(ValueError):
    def __init__(self, code, path):
        self.code, self.path = code, tuple(path)
        super().__init__(code)


def validate_shape(data):
    """Keep raw values intact and report actual JSON paths, not union labels."""
    try:
        return ContextAnalysisWire.model_validate(data)
    except ValidationError as exc:
        virtual = {'CREATE', 'KEEP', 'REVISE', 'WITHDRAW', 'PHENOMENON', 'JUDGMENT', 'GAP',
                   'NUMERIC', 'DISCLOSURE', 'QuoteAnchor', 'SourceSliceAnchor'}
        raise WireShapeError(validation_issues(data, exc, virtual)) from None


def validation_issues(data, exception, virtual):
    """Translate Pydantic union branches to actual raw JSON field paths."""
    issues = []
    for error in exception.errors(include_input=False, include_context=False, include_url=False):
        node, path = data, []
        for part in error['loc']:
            if isinstance(node, dict) and part in node:
                path.append(part); node = node[part]
            elif isinstance(node, list) and isinstance(part, int) and 0 <= part < len(node):
                path.append(part); node = node[part]
            elif part not in virtual:
                path.append(part); node = None
        issue = (tuple(path), error['type'])
        if issue not in issues:
            issues.append(issue)
    return issues


def _key(ref):
    return ref['record_id'], ref['version'], ref['kind']


def _refs(value, path=()):
    if isinstance(value, dict):
        if set(value) == {'record_id', 'version', 'kind'}:
            yield path, value
        else:
            for key, child in value.items():
                yield from _refs(child, (*path, key))
    elif isinstance(value, list):
        for index, child in enumerate(value):
            yield from _refs(child, (*path, index))


def _companies(payload):
    if 'company_id' in payload:
        return {payload['company_id']}
    if 'observation' in payload:
        return {payload['observation']['company_id']}
    if 'calculation' in payload:
        return {payload['calculation']['company_id']}
    return set(payload.get('companies', ()))


def selection_catalog(packet, projection):
    """One non-authoritative directory for schema and runtime membership."""
    company = packet['company_id']
    delivered = {_key(ref) for ref in projection['manifest']['record_refs']}
    records = [r for r in packet['records'] if _key(r['ref']) in delivered
               and company in _companies(r['payload'])]
    mutable = [r for r in records if r['ref']['kind'] in {'PHENOMENON', 'JUDGMENT', 'GAP'}]
    items = {i['item_id']: i['parent_requirement_id'] for i in packet['spec']['answer_items']
             if company in i['company_ids']}
    return copy.deepcopy({'company_id': company, 'items': items, 'parents': sorted(set(items.values())),
        'record_refs': [r['ref'] for r in records],
        'keep_targets': [r['ref'] for r in mutable if r['lifecycle'] == 'CURRENT'],
        'update_targets': [r['ref'] for r in mutable if r['lifecycle'] != 'WITHDRAWN'],
        'calculation_refs': [r['ref'] for r in records
            if r['ref']['kind'] == 'CALCULATION' and r['lifecycle'] == 'CURRENT'],
        'quote_ids': list(projection['manifest']['anchor_quote_ids']),
        'source_slice_ids': list(projection['manifest']['source_slice_ids'])})


def wire_schema(packet, projection):
    """Strict shape plus existing finite decision rules and shared directory.

    Local IDs/post-revision references are resolved by the backend because
    they do not exist until the response. No model-derived candidate is added.
    """
    from finresearch.workflow.analysis.context_generation import refine_schema, GENERATION as BASE_GENERATION, FOLLOWUP
    schema = refine_schema(ContextAnalysisWire.model_json_schema(), packet, projection)
    from finresearch.workflow.evidence.context_fact_catalog import SCHEMA_KEY, VERSION as FACT_CATALOG
    schema[SCHEMA_KEY] = FACT_CATALOG
    from finresearch.workflow.evidence.context_activation import SCHEMA_KEY as ACTIVATION_KEY, SNAPSHOT
    schema[ACTIVATION_KEY] = SNAPSHOT
    schema['x-generation-contract'] = GENERATION
    schema['x-base-decision-contract'] = BASE_GENERATION
    schema['x-followup-policy'] = FOLLOWUP
    from finresearch.workflow.analysis.context_generation import CONSTRUCTION_KEY, CONSTRUCTION_VERSION as CONSTRUCTION
    schema[CONSTRUCTION_KEY] = CONSTRUCTION
    from finresearch.workflow.projection.context_role_view import SCHEMA_KEY as ROLE_VIEW_KEY, VERSION as ROLE_VIEW
    schema[ROLE_VIEW_KEY] = ROLE_VIEW
    from finresearch.workflow.analysis.context_attribution import SCHEMA_KEY as ATTRIBUTION_KEY, VERSION as ATTRIBUTION
    schema[ATTRIBUTION_KEY] = ATTRIBUTION
    from finresearch.workflow.analysis.context_financial_assertions import SCHEMA_KEY as FINANCIAL_KEY, VERSION as FINANCIAL
    schema[FINANCIAL_KEY] = FINANCIAL
    from finresearch.workflow.evidence.context_derived_amounts import SCHEMA_KEY as AMOUNT_KEY, VERSION as AMOUNTS
    schema[AMOUNT_KEY] = AMOUNTS
    defs, catalog = schema['$defs'], selection_catalog(packet, projection)

    def choices(name, values):
        defs[name] = {'enum': copy.deepcopy(values)} if values else {'not': {}}
        return {'$ref': '#/$defs/' + name}

    delivered = choices('DeliveredRecordChoice', catalog['record_refs'])
    keep = choices('KeepTargetChoice', catalog['keep_targets'])
    update = choices('UpdateTargetChoice', catalog['update_targets'])
    calculation = choices('CalculationChoice', catalog['calculation_refs'])
    quote = choices('QuoteChoice', catalog['quote_ids'])
    source_slice = choices('SourceSliceChoice', catalog['source_slice_ids'])
    item = choices('ApplicableItemChoice', list(catalog['items']))
    parent = choices('ApplicableParentChoice', catalog['parents'])

    def restrict(model, field, constraint, *, array=False):
        properties = defs[model]['properties']
        old = properties[field]['items'] if array else properties[field]
        new = {'allOf': [old, constraint]}
        if array:
            properties[field]['items'] = new
        else:
            properties[field] = new

    restrict('Proposal', 'reviewed_refs', delivered, array=True)
    restrict('KeepMutation', 'target', keep)
    for model in ('ReviseMutation', 'WithdrawMutation'):
        restrict(model, 'target', update)
    restrict('CalculationAnchor', 'calculation_ref', calculation)
    restrict('QuoteAnchor', 'quote_id', quote)
    restrict('SourceSliceAnchor', 'source_slice_id', source_slice)
    restrict('EvidenceUse', 'quote_ids', quote, array=True)
    restrict('EvidenceUse', 'source_slice_ids', source_slice, array=True)
    for model in ('NumericPhenomenon', 'DisclosurePhenomenon', 'Judgment', 'Gap', 'MaterialNeed',
                  'AnswerItemEvaluation', 'EvidenceUse', 'FindingBoundary'):
        restrict(model, 'company_id', {'const': catalog['company_id']})
    for model in ('AnswerItemEvaluation', 'EvidenceUse', 'FindingBoundary'):
        restrict(model, 'item_id', item)
    for model in ('Judgment', 'MaterialNeed'):
        restrict(model, 'answer_item_ids', item, array=True)
    for model in ('Gap', 'MaterialNeed'):
        restrict(model, 'answer_requirement_ids', parent, array=True)
    from finresearch.workflow.analysis.context_generation import refine_construction_schema
    return refine_construction_schema(schema)


def bind_references(raw, packet, projection):
    """Validate identities and the whole local table before anchor expansion.

    Forward local references are valid. Graph cycles and business sufficiency
    remain later canonical gates. Input objects and frozen directories stay
    unchanged, including when a binding fails.
    """
    if not isinstance(raw, ContextAnalysisWire):
        raise TypeError('P2 binding requires the shape-validated raw contract')
    data = raw.model_dump(mode='json', exclude_unset=True)
    catalog = selection_catalog(packet, projection)
    company, items = catalog['company_id'], catalog['items']
    parents = set(items.values())
    records = {_key(r['ref']): r for r in packet['records']}
    by_id = {r['ref']['record_id']: r for r in packet['records']}
    delivered = {_key(ref) for ref in projection['manifest']['record_refs']}
    locals_, local_payloads, removed, targets = set(), {}, set(), set()
    mutations = data['proposal']['mutations']

    def fail(code, path):
        raise WireBindingError(code, path)

    def owner(payload, path):
        if company not in _companies(payload):
            fail('WRONG_COMPANY', path)

    def existing(ref, path):
        record = records.get(_key(ref))
        if record is None:
            fail('WRONG_VERSION_OR_KIND' if ref['record_id'] in by_id else 'NOT_DELIVERED_RECORD', path)
        if _key(ref) not in delivered:
            fail('NOT_DELIVERED_RECORD', path)
        owner(record['payload'], path)
        return record

    # Build all proposed symbols first. Do not infer an omitted ID or payload.
    for index, mutation in enumerate(mutations):
        path = ('proposal', 'mutations', index)
        operation = mutation['operation']
        if operation == 'CREATE':
            identifier = mutation['local_id']
            if identifier in by_id or any(k[0] == identifier for k in locals_):
                fail('LOCAL_ID_COLLISION', (*path, 'local_id'))
            payload = mutation['payload']
            target = (identifier, 1, payload['kind'])
        else:
            record = existing(mutation['target'], (*path, 'target'))
            identifier = mutation['target']['record_id']
            if identifier in targets:
                fail('DUPLICATE_MUTATION_TARGET', (*path, 'target'))
            targets.add(identifier)
            if record['lifecycle'] == 'WITHDRAWN':
                fail('WITHDRAWN_TARGET', (*path, 'target'))
            if operation == 'KEEP':
                if record['lifecycle'] != 'CURRENT':
                    fail('STALE_CANNOT_KEEP', (*path, 'target'))
                continue
            removed.add(_key(mutation['target']))
            if operation == 'WITHDRAW':
                continue
            payload = mutation['payload']
            if payload['kind'] != mutation['target']['kind']:
                fail('REVISE_KIND_CHANGED', (*path, 'payload', 'kind'))
            target = (identifier, mutation['target']['version'] + 1, payload['kind'])
        owner(payload, (*path, 'payload'))
        locals_.add(target)
        local_payloads[target] = payload

    def selected(ref, path):
        key = _key(ref)
        if key in locals_:
            return local_payloads[key]
        record = existing(ref, path)
        if key in removed or record['lifecycle'] == 'WITHDRAWN':
            fail('SUPERSEDED_OR_WITHDRAWN_REFERENCE', path)
        return record['payload']

    for index, ref in enumerate(data['proposal']['reviewed_refs']):
        existing(ref, ('proposal', 'reviewed_refs', index))

    # Targets/reviewed_refs refer to the input version; all other references
    # must resolve in the proposed view. This is not a graph-cycle evaluator.
    objects = [('proposal', 'relations'), ('proposal', 'needs'),
               ('answer_item_evaluations',), ('need_evaluations',),
               ('evidence_uses',), ('finding_boundaries',)]
    for index, mutation in enumerate(mutations):
        if mutation.get('payload') is not None:
            objects.append(('proposal', 'mutations', index, 'payload'))
    for path in objects:
        value = data
        for part in path:
            value = value[part]
        for ref_path, ref in _refs(value, path):
            selected(ref, ref_path)

    def item(row, path):
        if row['company_id'] != company:
            fail('WRONG_COMPANY', (*path, 'company_id'))
        if row['item_id'] not in items:
            fail('UNKNOWN_OR_INAPPLICABLE_ITEM', (*path, 'item_id'))

    evaluated = set()
    for index, row in enumerate(data['answer_item_evaluations']):
        path = ('answer_item_evaluations', index)
        item(row, path)
        if row['item_id'] in evaluated:
            fail('DUPLICATE_ITEM_EVALUATION', (*path, 'item_id'))
        evaluated.add(row['item_id'])
    for name in ('evidence_uses', 'finding_boundaries'):
        for index, row in enumerate(data[name]):
            item(row, (name, index))

    known_needs = {n['local_id'] for n in packet.get('research_needs', ())}
    seen_needs = set()
    for index, row in enumerate(data['need_evaluations']):
        path = ('need_evaluations', index, 'need_id')
        if row['need_id'] not in known_needs:
            fail('NOT_CURRENT_RESEARCH_NEED', path)
        if row['need_id'] in seen_needs:
            fail('DUPLICATE_NEED_EVALUATION', path)
        seen_needs.add(row['need_id'])
    if seen_needs != known_needs:
        fail('MISSING_CURRENT_NEED_EVALUATION', ('need_evaluations',))

    proposed_needs = set()
    for index, need in enumerate(data['proposal']['needs']):
        path = ('proposal', 'needs', index)
        owner(need, path)
        if need['local_id'] in proposed_needs:
            fail('DUPLICATE_PROPOSED_NEED', (*path, 'local_id'))
        proposed_needs.add(need['local_id'])
        for item_id in need['answer_item_ids']:
            if item_id not in items:
                fail('UNKNOWN_OR_INAPPLICABLE_ITEM', (*path, 'answer_item_ids'))
            if items[item_id] not in need['answer_requirement_ids']:
                fail('NEED_ITEM_PARENT_MISMATCH', path)
        if not set(need['answer_requirement_ids']) <= parents:
            fail('UNKNOWN_OR_INAPPLICABLE_PARENT', (*path, 'answer_requirement_ids'))
    for index, mutation in enumerate(mutations):
        payload = mutation.get('payload')
        if payload is None:
            continue
        path = ('proposal', 'mutations', index, 'payload')
        if payload['kind'] == 'JUDGMENT' and not set(payload['answer_item_ids']) <= set(items):
            fail('UNKNOWN_OR_INAPPLICABLE_ITEM', (*path, 'answer_item_ids'))
        if payload['kind'] == 'GAP':
            if not set(payload['answer_requirement_ids']) <= parents:
                fail('UNKNOWN_OR_INAPPLICABLE_PARENT', (*path, 'answer_requirement_ids'))
            ids = {k[0] for k in records if k not in removed} | {k[0] for k in locals_}
            if not set(payload['affected_record_ids']) <= ids:
                fail('UNKNOWN_AFFECTED_RECORD', (*path, 'affected_record_ids'))
            for identifier in payload['affected_record_ids']:
                if identifier in by_id:
                    existing(by_id[identifier]['ref'], (*path, 'affected_record_ids'))

    quote_ids = set(catalog['quote_ids'])
    slice_ids = set(catalog['source_slice_ids'])
    calculation_refs = {_key(ref) for ref in catalog['calculation_refs']}
    for index, mutation in enumerate(mutations):
        payload = mutation.get('payload')
        if payload is None or payload['kind'] != 'PHENOMENON':
            continue
        anchor = payload['anchor']
        path = ('proposal', 'mutations', index, 'payload', 'anchor')
        if 'calculation_ref' in anchor and _key(anchor['calculation_ref']) not in calculation_refs:
            fail('CALCULATION_NOT_CURRENT_FOR_ANCHOR', (*path, 'calculation_ref'))
        if 'quote_id' in anchor and anchor['quote_id'] not in quote_ids:
            fail('QUOTE_NOT_DELIVERED_FOR_ANCHOR', (*path, 'quote_id'))
        if 'source_slice_id' in anchor and anchor['source_slice_id'] not in slice_ids:
            fail('SLICE_NOT_DELIVERED_FOR_ANCHOR', (*path, 'source_slice_id'))
    for index, use in enumerate(data['evidence_uses']):
        if not set(use['quote_ids']) <= quote_ids:
            fail('QUOTE_NOT_DELIVERED_FOR_ANCHOR', ('evidence_uses', index, 'quote_ids'))
        if not set(use['source_slice_ids']) <= slice_ids:
            fail('SLICE_NOT_DELIVERED_FOR_ANCHOR', ('evidence_uses', index, 'source_slice_ids'))
    from finresearch.workflow.evidence.context_evidence import fact_ranges, ranges_overlap
    scoped_relations = []
    for index, relation in enumerate(data['proposal']['relations']):
        path = ('proposal', 'relations', index, 'source_fact_ref')
        scope = relation.get('source_fact_ref')
        ranges = None
        if scope is not None:
            fact = selected(scope, path)
            judgment = selected(relation['judgment_ref'], ('proposal', 'relations', index, 'judgment_ref'))
            if (fact['kind'] != 'PHENOMENON' or _key(scope) not in
                    {_key(r) for r in judgment.get('phenomenon_refs', ())}):
                fail('SOURCE_FACT_NOT_A_JUDGMENT_INPUT', path)
            owner(fact, path)
            ranges = fact_ranges(packet, projection, fact)
            anchor = fact.get('anchor', {})
            if 'calculation_ref' in anchor:
                valid = relation['source_ref'] == anchor['calculation_ref'] and not relation['locator_indexes']
            elif ranges is not None:
                indexes = {r['locator_index'] for r in ranges if _key(r['source_ref']) == _key(relation['source_ref'])}
                valid = bool(indexes) and bool(relation['locator_indexes']) and set(relation['locator_indexes']) <= indexes
            else:
                valid = _key(relation['source_ref']) in {_key(r) for r in fact.get('dependencies', ())}
            if not valid:
                fail('SOURCE_FACT_SOURCE_OR_LOCATOR_DIFFERS', path)
        for other, other_ranges in scoped_relations:
            if (scope is None and other.get('source_fact_ref') is None
                    or _key(relation['judgment_ref']) != _key(other['judgment_ref'])
                    or _key(relation['source_ref']) != _key(other['source_ref'])
                    or relation['relation'] == other['relation']
                    or 'CONTEXT' in (relation['relation'], other['relation'])):
                continue
            a, b = set(relation['locator_indexes']), set(other['locator_indexes'])
            if (not a or not b or a & b) and ranges_overlap(ranges, other_ranges):
                fail('CONFLICTING_OVERLAPPING_RELATION_DECLARATIONS', path)
        scoped_relations.append((relation, ranges))
    return frozenset(locals_)
