"""Explicit owned selections -> existing strict wire, never business acceptance.

Only selected facts expand. The original numeric/quote interpreter still owns
financial statements, and the original C4/CAS chain still accepts or rejects.
"""
import copy
from dataclasses import dataclass
from pydantic import ValidationError

from finresearch.contracts.context_choices import ChoiceResponse, PurposeChoiceResponse, PURPOSE_POLICY, INTENT, COMPILER
from finresearch.contracts.metrics import stable_sha256
from finresearch.workflow.choices.context_choices import build_choice_catalog, _bind_verified_choices, purpose_selection_members
from finresearch.workflow.evidence.context_evidence import ref_key, quote_ranges, ranges_overlap
from finresearch.workflow.analysis.context_attribution import KINDS
from finresearch.workflow.choices.context_wire import validate_shape, bind_references, WireShapeError, WireBindingError, validation_issues

VERSION = COMPILER
SOURCE_KINDS = {'EVIDENCE', 'OBSERVATION', 'CALCULATION'}


class ChoiceCompileError(ValueError):
    def __init__(self, code, path):
        self.code, self.path = code, path
        super().__init__(code + ' at ' + path)


@dataclass(frozen=True)
class CompiledChoiceResponse:
    wire: dict
    provenance: dict


def validate_choice_shape(raw, *, model=ChoiceResponse):
    try:
        return model.model_validate(raw)
    except ValidationError as exc:
        virtual = {'CREATE', 'KEEP', 'REVISE', 'WITHDRAW', 'NUMBER', 'DISCLOSURE', 'JUDGMENT', 'GAP',
            'GROUP', 'SOURCE', 'FACT_REF', 'LOCAL', 'EXISTING', 'REVISED', 'INPUT', 'SELECTION', 'PURPOSE',
            'QuoteAnchor', 'SourceSliceAnchor', 'FACT'}
        raise WireShapeError(validation_issues(raw, exc, virtual)) from None


def compile_choice_response(context, raw, *, candidate_observer=None):
    """No reads, writes, model calls, missing decisions or prose-based repair."""
    purpose_policy = (context.get('analysis_ingress') or {}).get('adoption_policy') == PURPOSE_POLICY
    response = (PurposeChoiceResponse if purpose_policy else ChoiceResponse).model_validate(raw)
    catalog = build_choice_catalog(context)
    if response.catalog_sha256 != catalog.digest:
        raise ChoiceCompileError('WRONG_SELECTION_CATALOG', '/catalog_sha256')
    if candidate_observer is not None:
        candidate_observer(catalog, response)
    company = catalog.company_id
    packet = context['canonical_packet']
    records = {ref_key(r['ref']): r for r in packet['records']}
    source_aliases = {}
    if purpose_policy:
        from finresearch.workflow.choices.context_shared_choices import _fact_catalog
        source_aliases = {alias: set(f.alias_choice_ids) for f in _fact_catalog(context, catalog).choices.values()
                          if f.kind == 'SOURCE' for alias in f.alias_choice_ids}
    origins, generated = [], {}
    plans, locals_, revised, removed, targets = [], {}, {}, set(), set()
    relations, relation_bases, relation_texts = {}, {}, {}

    def fail(code, path):
        raise ChoiceCompileError(code, path)

    def checked_ref(identifier, path):
        if identifier not in catalog.references:
            fail('UNKNOWN_REFERENCE_CHOICE', path)
        return catalog.references[identifier]

    def origin(path, refs=(), **extra):
        origins.append({'path': path, 'refs': copy.deepcopy(list(refs)), **extra})

    def intent(item, *, numbers=(), disclosures=(), actions=(), path='/'):
        value = {'contract_revision': INTENT, 'catalog_sha256': catalog.digest,
            'items': [] if item is None else [{'item_id': item, 'numbers': list(numbers), 'disclosures': list(disclosures)}],
            'card_actions': list(actions)}
        try:
            return _bind_verified_choices(catalog, value)
        except ValidationError as exc:
            raise RuntimeError('Choice compiler produced an invalid membership intent') from exc
        except ValueError as exc:
            raise ChoiceCompileError('INVALID_EXPLICIT_CHOICE', path) from exc

    def payload_kind(payload):
        return 'PHENOMENON' if payload.kind in {'NUMBER', 'DISCLOSURE'} else payload.kind

    for index, mutation in enumerate(response.mutations):
        path = '/mutations/' + str(index)
        plan = {'mutation': mutation, 'path': path, 'index': index, 'output': [], 'roots': None, 'busy': False}
        if mutation.operation == 'CREATE':
            if mutation.local_id in locals_ or any(r['ref']['record_id'] == mutation.local_id for r in packet['records']):
                fail('DUPLICATE_OR_EXISTING_LOCAL_ID', path + '/local_id')
            plan['ref'] = {'record_id': mutation.local_id, 'version': 1, 'kind': payload_kind(mutation.payload)}
            locals_[mutation.local_id] = plan
        else:
            entry = checked_ref(mutation.reference_choice_id, path + '/reference_choice_id')
            key = ref_key(entry.ref)
            if key in targets:
                fail('DUPLICATE_MUTATION_TARGET', path)
            targets.add(key)
            intent(None, actions=[{'reference_choice_id': mutation.reference_choice_id,
                                   'action': mutation.operation, 'reason': mutation.reason}], path=path)
            plan['target'] = entry.ref.model_dump(mode='json')
            plan['ref'] = plan['target']
            if mutation.operation in {'REVISE', 'WITHDRAW'}:
                removed.add(key)
            if mutation.operation == 'REVISE':
                if payload_kind(mutation.payload) != entry.ref.kind:
                    fail('REVISION_KIND_CHANGED', path + '/payload/kind')
                plan['ref'] = dict(plan['target'], version=entry.ref.version + 1)
                revised[mutation.reference_choice_id] = plan
        plans.append(plan)

    def existing_meta(entry, path):
        ref = entry.ref.model_dump(mode='json')
        if entry.lifecycle != 'CURRENT' or entry.validation == 'REJECTED' or ref_key(ref) in removed:
            fail('REFERENCE_IS_NOT_CURRENT_AFTER_DECLARED_ACTIONS', path)
        payload = records[ref_key(ref)]['payload']
        bases = []
        if payload['kind'] == 'PHENOMENON':
            bases = [{'ref': copy.deepcopy(r), 'locator_indexes': []} for r in payload['dependencies']
                     if r['kind'] in SOURCE_KINDS]
        return {'ref': ref, 'payload': payload, 'bases': bases, 'bindings': [], 'source_ids': set(), 'inputs': None}

    def exact_sources(fact):
        if fact['source_ids']:
            return set().union(*(source_aliases.get(identifier, {identifier}) for identifier in fact['source_ids']))
        payload = fact['payload']
        if payload['kind'] != 'PHENOMENON' or payload.get('phenomenon_type') != 'DISCLOSURE':
            return set()
        from finresearch.workflow.evidence.context_evidence import _slice
        from finresearch.workflow.evidence.evidence_units import issuer_prefix
        dependencies = {ref_key(r) for r in payload.get('dependencies', ())}
        matched = set()
        for identifier, source in catalog.sources.items():
            if not source.selectable or source.fiscal_years != (payload['fiscal_year'],):
                continue
            anchor = source.anchor.model_dump(mode='json')
            if 'quote_id' in anchor:
                quote = next(q for q in packet['quote_units'] if q['quote_id'] == anchor['quote_id'])
                text, issuer = quote['raw_quote'], quote['issuer']
            else:
                value = _slice(packet, context['projection']['payload']['source_slices'][anchor['source_slice_id']]['origin'])
                text, issuer = value.text, value.issuer
            refs = {ref_key(catalog.references[i].ref) for i in source.reference_choice_ids}
            if payload.get('statement') == issuer_prefix(issuer) + text and refs <= dependencies:
                matched.add(identifier)
        return matched

    def source_purpose(root, source_id, path):
        """Exact one-source purpose; never infer SUPPORT or use a group-wide role."""
        found = []
        if root['inputs'] is not None:
            for index, facts in enumerate(root['inputs']):
                if any(source_id in exact_sources(fact) for fact in facts):
                    found.append((root['input_purposes'][index], root['input_purpose_paths'][index]))
        else:
            source = catalog.sources[source_id]
            source_refs = {ref_key(catalog.references[i].ref) for i in source.reference_choice_ids}
            # Existing judgments use only actual accepted relations in their
            # current explicit phenomenon closure; no missing relation is filled.
            fact_refs = {ref_key(r) for r in root['payload'].get('phenomenon_refs', ())}
            matching_facts = {key for key in fact_refs if key in records and source_id in exact_sources({
                'payload': records[key]['payload'], 'source_ids': set()})}
            if matching_facts:
                anchor = source.anchor.model_dump(mode='json')
                regions = (quote_ranges(packet, next(q for q in packet['quote_units'] if q['quote_id'] == anchor['quote_id']))
                           if 'quote_id' in anchor else [context['projection']['payload']['source_slices'][anchor['source_slice_id']]['origin']])
                for index, relation in enumerate(packet.get('relations', ())):
                    if ref_key(relation['judgment_ref']) != ref_key(root['ref']) or ref_key(relation['source_ref']) not in source_refs:
                        continue
                    if relation.get('source_fact_ref') is not None and ref_key(relation['source_fact_ref']) not in matching_facts:
                        continue
                    if relation.get('locator_indexes') and not all(
                            (r.locator_index if hasattr(r, 'locator_index') else r['locator_index']) in relation['locator_indexes'] for r in regions):
                        continue
                    found.append((relation['relation'], '/canonical_packet/relations/' + str(index)))
        # Additional explicit relations cannot contradict the same adopted
        # physical source, including a CONTEXT/directional conflict.
        if found:
            source = catalog.sources[source_id]
            refs = {ref_key(catalog.references[i].ref) for i in source.reference_choice_ids}
            anchor = source.anchor.model_dump(mode='json')
            regions = (quote_ranges(packet, next(q for q in packet['quote_units'] if q['quote_id'] == anchor['quote_id']))
                       if 'quote_id' in anchor else [context['projection']['payload']['source_slices'][anchor['source_slice_id']]['origin']])
            for index, extra in enumerate(response.extra_relations):
                if not any(ref_key(v['ref']) == ref_key(root['ref']) for v in resolve(extra.judgment, '/extra_relations/' + str(index))):
                    continue
                if ref_key(checked_ref(extra.source_reference_choice_id, path).ref) not in refs:
                    continue
                if extra.locator_indexes and not any((r.locator_index if hasattr(r, 'locator_index') else r['locator_index']) in extra.locator_indexes for r in regions):
                    continue
                found.append((extra.purpose.relation, '/extra_relations/' + str(index) + '/purpose'))
        roles = {role for role, _ in found}
        if not roles:
            fail('ADOPTED_SOURCE_HAS_NO_EXPLICIT_INPUT_PURPOSE', path)
        if len(roles) != 1:
            fail('ADOPTED_SOURCE_HAS_AMBIGUOUS_INPUT_PURPOSE', path)
        return next(iter(roles)), sorted({p for _, p in found})

    def resolve(ref, path):
        if ref.kind == 'LOCAL':
            if ref.local_id not in locals_:
                fail('UNKNOWN_LOCAL_FINDING', path)
            return emit_plan(locals_[ref.local_id])
        entry = checked_ref(ref.reference_choice_id, path + '/reference_choice_id')
        if ref.kind == 'REVISED':
            if ref.reference_choice_id not in revised:
                fail('NO_EXPLICIT_REVISION_FOR_POST_REFERENCE', path)
            return emit_plan(revised[ref.reference_choice_id])
        return [existing_meta(entry, path)]

    def selected_fact(fact, seed, path, output, reason, *, forced=None):
        if fact.kind == 'FACT_REF':
            values = resolve(fact.ref, path + '/ref')
            if any(v['ref']['kind'] != 'PHENOMENON' for v in values):
                fail('JUDGMENT_INPUT_REQUIRES_PHENOMENA', path)
            origin(path + '/ref', [v['ref'] for v in values], action='EXPLICIT_FACT_REFERENCE')
            return values
        if fact.kind == 'NUMBER':
            bound = intent(fact.item_id, numbers=[{'calculation_choice_id': fact.calculation_choice_id,
                                                 'purpose': fact.purpose}], path=path)
            choice = catalog.calculations[fact.calculation_choice_id]
            specifications = [{'anchor': {'calculation_ref': bound['numbers'][0]['ref']},
                'fiscal_year': choice.comparison_period[-1], 'phenomenon_type': 'NUMERIC',
                'bases': [{'ref': bound['numbers'][0]['ref'], 'locator_indexes': []}],
                'bindings': [], 'source_ids': set(), 'source_identity': fact.calculation_choice_id}]
        else:
            bound = intent(fact.item_id, disclosures=[fact.selection.model_dump(mode='json')], path=path + '/selection')
            declaration = bound['disclosures'][0]
            specifications = []
            for source_id in declaration['source_choice_ids']:
                source = catalog.sources[source_id]
                anchor = source.anchor.model_dump(mode='json')
                regions = (quote_ranges(packet, next(q for q in packet['quote_units'] if q['quote_id'] == anchor['quote_id']))
                    if 'quote_id' in anchor else [context['projection']['payload']['source_slices'][anchor['source_slice_id']]['origin']])
                bases = {}
                for region in regions:
                    r = region.model_dump(mode='json') if hasattr(region, 'model_dump') else region
                    key = ref_key(r['source_ref'])
                    row = bases.setdefault(key, {'ref': r['source_ref'], 'locator_indexes': set(), 'source_ranges': []})
                    row['locator_indexes'].add(r['locator_index'])
                    row['source_ranges'].append(r)
                specifications.append({'anchor': anchor, 'fiscal_year': source.fiscal_years[0],
                    'phenomenon_type': 'DISCLOSURE',
                    'bases': [dict(bases[k], locator_indexes=sorted(bases[k]['locator_indexes'])) for k in sorted(bases)],
                    'bindings': [declaration], 'source_ids': {source_id}, 'source_identity': source_id})
        if forced is not None and forced['version'] > 1 and len(specifications) != 1:
            fail('ONE_REVISION_CANNOT_EXPAND_TO_MULTIPLE_RECORDS', path)
        result = []
        for specification in specifications:
            ref = forced if forced is not None and len(specifications) == 1 else {
                'record_id': 'choice-fact-' + stable_sha256({'compiler': VERSION, 'seed': seed,
                    'source': specification['source_identity']})[:32], 'version': 1, 'kind': 'PHENOMENON'}
            if (ref_key(ref) in generated or ref['version'] == 1 and any(r['ref']['record_id'] == ref['record_id'] for r in packet['records'])
                    or ref is not forced and ref['record_id'] in locals_):
                fail('GENERATED_FACT_ID_COLLISION', path)
            payload = {'kind': 'PHENOMENON', 'company_id': company,
                'fiscal_year': specification['fiscal_year'], 'phenomenon_type': specification['phenomenon_type'],
                'anchor': specification['anchor'], 'relevance': fact.relevance, 'limitations': list(fact.limitations)}
            operation = 'REVISE' if ref['version'] > 1 else 'CREATE'
            mutation = {'operation': operation, 'reason': reason, 'payload': payload}
            if operation == 'REVISE':
                mutation['target'] = dict(ref, version=ref['version'] - 1)
            else:
                mutation['local_id'] = ref['record_id']
            output.append(mutation)
            meta = {'ref': ref, 'payload': payload, 'bases': specification['bases'],
                    'bindings': specification['bindings'], 'source_ids': specification['source_ids'], 'inputs': None}
            generated[ref_key(ref)] = meta
            result.append(meta)
            origin(path, [ref], selected_source=specification['source_identity'], action=operation)
        return result

    def add_relation(judgment, base, purpose, path, source_fact=None):
        if base['ref']['kind'] not in SOURCE_KINDS:
            fail('RELATION_SOURCE_IS_NOT_A_REGISTERED_SOURCE', path)
        value = {'judgment_ref': judgment, 'source_ref': base['ref'],
            'locator_indexes': list(base['locator_indexes']), **purpose.model_dump(mode='json'), 'evaluation_source': 'MODEL_SELF'}
        identity = (ref_key(judgment), ref_key(base['ref']), tuple(value['locator_indexes']))
        if source_fact is not None:
            value['source_fact_ref'] = copy.deepcopy(source_fact)
            identity = (*identity, ref_key(source_fact))
        for previous_key, previous in relations.items():
            if (previous_key[:2] != identity[:2] or previous['relation'] == value['relation']
                    or 'CONTEXT' in (previous['relation'], value['relation'])):
                continue
            a, b = set(previous['locator_indexes']), set(value['locator_indexes'])
            if (not a or not b or a & b) and ranges_overlap(relation_bases[previous_key], base.get('source_ranges')):
                fail('CONFLICTING_OVERLAPPING_RELATION_DECLARATIONS', path)
        if identity in relations and relations[identity] != value:
            if source_fact is None or relations[identity]['relation'] != value['relation']:
                fail('CONFLICTING_OVERLAPPING_RELATION_DECLARATIONS', path)
        texts = relation_texts.setdefault(identity, [])
        declared = purpose.model_dump(mode='json')
        if declared not in texts:
            texts.append(declared)
        value['explanation'] = '\n'.join(dict.fromkeys(p['explanation'] for p in texts))
        value['assertion_ceiling'] = '\n'.join(dict.fromkeys(p['assertion_ceiling'] for p in texts))
        relations[identity] = value
        relation_bases[identity] = base.get('source_ranges')
        origin(path, [judgment, base['ref']], action='DECLARED_RELATION', relation=purpose.relation,
            source_fact_ref=source_fact, declared_purpose=declared, source_ranges=base.get('source_ranges'))

    def emit_plan(plan):
        if plan['roots'] is not None:
            return plan['roots']
        if plan['busy']:
            fail('CYCLIC_CHOICE_DECLARATION', plan['path'])
        plan['busy'] = True
        mutation, ref, path = plan['mutation'], plan['ref'], plan['path']
        output = plan['output']
        if mutation.operation in {'KEEP', 'WITHDRAW'}:
            output.append({'operation': mutation.operation, 'target': plan['target'], 'reason': mutation.reason})
            if mutation.operation == 'WITHDRAW':
                roots = []
            else:
                roots = [existing_meta(catalog.references[mutation.reference_choice_id], path)]
            origin(path, [plan['target']], action=mutation.operation)
        elif mutation.payload.kind in {'NUMBER', 'DISCLOSURE'}:
            roots = selected_fact(mutation.payload, ref, path + '/payload', output, mutation.reason, forced=ref)
        elif mutation.payload.kind == 'GAP':
            payload = mutation.payload.model_dump(mode='json')
            roots = [{'ref': ref, 'payload': payload, 'bases': [], 'bindings': [], 'source_ids': set(), 'inputs': None}]
        else:
            payload_model = mutation.payload
            inputs = []
            for index, input_ in enumerate(payload_model.inputs):
                input_path = path + '/payload/inputs/' + str(index)
                facts = selected_fact(input_.fact, {'judgment': ref, 'input': index}, input_path + '/fact', output,
                                      input_.purpose.explanation)
                inputs.append(facts)
                for fact in facts:
                    for base in fact['bases']:
                        add_relation(ref, base, input_.purpose, input_path + '/purpose', source_fact=fact['ref'])
            flat = [fact for group in inputs for fact in group]
            dependencies = {ref_key(fact['ref']): fact['ref'] for fact in flat}
            for fact in flat:
                for base in fact['bases']:
                    dependencies[ref_key(base['ref'])] = base['ref']
            for extra in payload_model.extra_dependencies:
                dependencies[ref_key(extra)] = extra.model_dump(mode='json')
            payload = payload_model.model_dump(mode='json', exclude={'inputs', 'extra_dependencies'})
            payload.update(company_id=company, phenomenon_refs=list({ref_key(f['ref']): f['ref'] for f in flat}.values()),
                           dependencies=list(dependencies.values()))
            roots = [{'ref': ref, 'payload': payload, 'bases': [], 'bindings': [],
                      'source_ids': set().union(*(f['source_ids'] for f in flat)), 'inputs': inputs,
                      'input_purposes': [v.purpose.relation for v in payload_model.inputs],
                      'input_purpose_paths': [path + '/payload/inputs/' + str(i) + '/purpose'
                                              for i in range(len(payload_model.inputs))]}]
        if mutation.operation not in {'KEEP', 'WITHDRAW'} and mutation.payload.kind in {'GAP', 'JUDGMENT'}:
            if ref_key(ref) in generated:
                fail('GENERATED_ROOT_ID_COLLISION', path)
            generated[ref_key(ref)] = roots[0]
            row = {'operation': mutation.operation, 'reason': mutation.reason, 'payload': roots[0]['payload']}
            row['local_id' if mutation.operation == 'CREATE' else 'target'] = ref['record_id'] if mutation.operation == 'CREATE' else plan['target']
            output.append(row)
            origin(path + '/payload', [ref], action=mutation.operation)
        plan['roots'], plan['busy'] = roots, False
        return roots

    for plan in plans:
        emit_plan(plan)
    result = {'wire_contract': 'CONTEXT_ANALYSIS_SELECTION_2', 'contract_revision': 'unified_quality_1',
        'proposal': {'reviewed_refs': [], 'mutations': [m for p in plans for m in p['output']], 'relations': [], 'needs': []},
        'answer_item_evaluations': [], 'need_evaluations': [], 'evidence_uses': [], 'finding_boundaries': []}
    for index, identifier in enumerate(response.reviewed_reference_choice_ids):
        result['proposal']['reviewed_refs'].append(checked_ref(identifier, '/reviewed_reference_choice_ids/' + str(index)).ref.model_dump(mode='json'))

    for item_index, item in enumerate(response.items):
        if item.item_id not in catalog.items:
            fail('UNKNOWN_OWNED_ITEM', '/items/' + str(item_index) + '/item_id')
        evaluation = {'company_id': company, 'item_id': item.item_id, 'status': item.status,
            'finding_refs': [], 'finding_reviews': [], 'gap_refs': [r.model_dump(mode='json') for r in item.gap_refs],
            'explanation': item.explanation, 'limitation_requirements': [q.model_dump(mode='json') for q in item.limitation_requirements],
            'evaluation_source': 'MODEL_SELF'}
        for finding_index, finding in enumerate(item.findings):
            path = '/items/' + str(item_index) + '/findings/' + str(finding_index)
            roots = resolve(finding.ref, path + '/ref')
            if not roots or any(r['ref']['kind'] not in {'PHENOMENON', 'JUDGMENT'} for r in roots):
                fail('OWNED_FINDING_IS_NOT_A_CURRENT_FINDING', path + '/ref')
            for root in roots:
                ref, payload = root['ref'], root['payload']
                evaluation['finding_refs'].append(ref)
                evaluation['finding_reviews'].append({'finding_ref': ref, **finding.review.model_dump(mode='json')})
                numeric = payload['kind'] == 'PHENOMENON' and payload.get('phenomenon_type') == 'NUMERIC'
                if numeric:
                    if finding.attribution is not None:
                        fail('NUMERIC_ATTRIBUTION_IS_PROGRAM_OWNED', path + '/attribution')
                    attribution = {'attributed_speaker': 'NOT_APPLICABLE', 'fact_type': 'REGISTERED_CALCULATION'}
                else:
                    if finding.attribution is None:
                        fail('EXPLICIT_ATTRIBUTION_REQUIRED', path + '/attribution')
                    attribution = finding.attribution.model_dump(mode='json')
                result['finding_boundaries'].append({'company_id': company, 'item_id': item.item_id, 'finding_ref': ref,
                    'unknowns': list(finding.unknowns), 'fact_kind': KINDS[attribution['fact_type']], 'attribution': attribution})
                declarations = []
                for adoption_index, adoption in enumerate(finding.adoptions):
                    adoption_path = path + '/adoptions/' + str(adoption_index)
                    if adoption.kind == 'PURPOSE':
                        if not purpose_policy:
                            fail('PURPOSE_ADOPTION_REQUIRES_FROZEN_POLICY', adoption_path)
                        try:
                            selected = purpose_selection_members(catalog, item.item_id, adoption.selection)
                        except ValueError as exc:
                            raise ChoiceCompileError('INVALID_EXPLICIT_CHOICE', adoption_path + '/selection') from exc
                        for source_id in selected['source_choice_ids']:
                            if payload['kind'] == 'JUDGMENT':
                                role, purpose_paths = source_purpose(root, source_id, adoption_path)
                            else:
                                role, purpose_paths = finding.review.contribution, [path + '/review/contribution']
                                if source_id not in exact_sources(root):
                                    fail('ADOPTION_SOURCE_NOT_THE_ACTUAL_FACT', adoption_path)
                            member = {'kind': 'SOURCE', 'source_choice_id': source_id,
                                      'facet_id': selected['facet_id'], 'role': role}
                            declarations.extend(intent(item.item_id, disclosures=[member],
                                path=adoption_path + '/selection')['disclosures'])
                            origin(adoption_path, [ref], action='PURPOSE_BOUND_SOURCE_ADOPTION',
                                selected_source=source_id, role=role, purpose_paths=purpose_paths)
                    elif adoption.kind == 'SELECTION':
                        declarations.extend(intent(item.item_id, disclosures=[adoption.selection.model_dump(mode='json')],
                                                   path=adoption_path + '/selection')['disclosures'])
                    else:
                        if root['inputs'] is None:
                            if adoption.input_index != 0:
                                fail('FACT_ADOPTION_INDEX_OUTSIDE_INPUT', adoption_path)
                            facts = [root]
                        elif adoption.input_index >= len(root['inputs']):
                            fail('FACT_ADOPTION_INDEX_OUTSIDE_INPUT', adoption_path)
                        else:
                            facts = root['inputs'][adoption.input_index]
                        bindings = [b for fact in facts for b in fact['bindings']]
                        if not bindings:
                            fail('NO_DISCLOSURE_SELECTION_AT_ADOPTION_INPUT', adoption_path)
                        for binding in bindings:
                            if binding['item_id'] != item.item_id:
                                fail('ADOPTION_INPUT_BELONGS_TO_ANOTHER_ITEM', adoption_path)
                            # A direct group denotes several actual roots. Each
                            # root adopts its own selected member, never siblings.
                            chosen = set(binding['source_choice_ids']) & root['source_ids']
                            declarations.append(dict(binding, source_choice_ids=sorted(chosen)))
                    origin(adoption_path, [ref], action='EXPLICIT_ADOPTION_DECLARATION')
                seen = set()
                for declaration in declarations:
                    if declaration['facet_id'] is None:
                        continue  # Explicit context-only selection is not adoption.
                    source_ids = declaration['source_choice_ids']
                    anchors = [catalog.sources[s].anchor.model_dump(mode='json') for s in source_ids]
                    use = {'company_id': company, 'item_id': item.item_id, 'finding_ref': ref,
                        'facet_ids': [declaration['facet_id']], 'quote_ids': sorted({a['quote_id'] for a in anchors if 'quote_id' in a}),
                        'source_slice_ids': sorted({a['source_slice_id'] for a in anchors if 'source_slice_id' in a}),
                        'role': declaration['role'], 'explanation': finding.review.observation}
                    signature = stable_sha256(use)
                    if signature not in seen:
                        result['evidence_uses'].append(use)
                        seen.add(signature)
                origin(path, [ref], action='OWNED_REVIEW_AND_BOUNDARY')
        result['answer_item_evaluations'].append(evaluation)
    for index, relation in enumerate(response.extra_relations):
        path = '/extra_relations/' + str(index)
        roots = resolve(relation.judgment, path + '/judgment')
        if len(roots) != 1 or roots[0]['ref']['kind'] != 'JUDGMENT':
            fail('EXTRA_RELATION_TARGET_IS_NOT_ONE_JUDGMENT', path)
        source = checked_ref(relation.source_reference_choice_id, path + '/source_reference_choice_id').ref.model_dump(mode='json')
        add_relation(roots[0]['ref'], {'ref': source, 'locator_indexes': relation.locator_indexes}, relation.purpose, path)
    result['proposal']['relations'] = list(relations.values())
    result['proposal']['needs'] = [n.model_dump(mode='json', exclude_unset=True) for n in response.needs]
    for index, evaluation in enumerate(response.need_evaluations):
        refs = [r['ref'] for j, ref in enumerate(evaluation.findings)
                for r in resolve(ref, '/need_evaluations/' + str(index) + '/findings/' + str(j))]
        result['need_evaluations'].append({**evaluation.model_dump(mode='json', exclude={'findings'}),
                                         'finding_refs': refs, 'evaluation_source': 'MODEL_SELF'})
    # Rare native GAP/need/qualifier fields retain full explicit refs. Expand
    # only typed reference objects, never strings inside prose.
    def rewrite(value):
        if isinstance(value, list):
            out = []
            for child in value:
                if isinstance(child, dict) and set(child) == {'record_id', 'version', 'kind'} and child['record_id'] in locals_:
                    roots = emit_plan(locals_[child['record_id']])
                    if child['version'] != 1 or any(r['ref']['kind'] != child['kind'] for r in roots):
                        fail('FULL_LOCAL_REFERENCE_KIND_OR_VERSION_DIFFERS', '/native_references')
                    out.extend(copy.deepcopy(r['ref']) for r in roots)
                else:
                    out.append(rewrite(child))
            return out
        if isinstance(value, dict):
            restored = {k: rewrite(v) for k, v in value.items()}
            if value.get('kind') == 'GAP' and 'affected_record_ids' in value:
                restored['affected_record_ids'] = [ref['ref']['record_id']
                    for identifier in value['affected_record_ids']
                    for ref in (emit_plan(locals_[identifier]) if identifier in locals_
                                else [{'ref': {'record_id': identifier}}])]
            return restored
        return value
    result = rewrite(result)
    try:
        validated = validate_shape(result)
    except WireShapeError as exc:
        raise RuntimeError('Choice compiler produced an invalid strict-wire shape') from exc
    # Reference errors retain the old strict binding authority. No financial
    # response is accepted here; business/number/adoption/CAS must still run.
    try:
        bind_references(validated, packet, context['projection'])
    except WireBindingError as exc:
        # An inherited native GAP/need/qualifier can still contain full refs.
        # Never report a generated strict-wire path as the model's raw field.
        path = exc.path
        selected = result
        for part in path:
            if isinstance(selected, dict) and part in selected or isinstance(selected, list) and isinstance(part, int) and 0 <= part < len(selected):
                selected = selected[part]
            else:
                selected = None
                break
        def native_path(value, parts=()):
            if isinstance(selected, dict) and set(selected) == {'record_id', 'version', 'kind'} and value == selected:
                return parts
            children = value.items() if isinstance(value, dict) else enumerate(value) if isinstance(value, list) else ()
            for key, child in children:
                found = native_path(child, (*parts, key))
                if found is not None:
                    return found
            return None
        direct = native_path(response.model_dump(mode='json'))
        if direct is not None:
            raw_path = ''.join('/' + str(p).replace('~', '~0').replace('/', '~1') for p in direct)
        elif path[:2] == ('proposal', 'mutations') and len(path) > 2:
            owner = [plan for plan in plans for _ in plan['output']][path[2]]
            raw_path = owner['path'] + ('/payload' if len(path) > 3 else '')
        elif path[:2] == ('proposal', 'needs'):
            raw_path = '/needs' + ('/' + str(path[2]) if len(path) > 2 else '')
        elif path and path[0] == 'answer_item_evaluations':
            raw_path = '/items' + ('/' + str(path[1]) if len(path) > 1 else '')
        elif path and path[0] == 'need_evaluations':
            raw_path = '/need_evaluations' + ('/' + str(path[1]) if len(path) > 1 else '')
        else:
            raw_path = '/extra_relations' if path[:2] == ('proposal', 'relations') else '/mutations'
        raise ChoiceCompileError(exc.code, raw_path) from exc
    return CompiledChoiceResponse(copy.deepcopy(result), {'compiler': VERSION,
        'input_wire': response.wire_contract, 'selection_sha256': stable_sha256(response.model_dump(mode='json')),
        'catalog_sha256': catalog.digest, 'expanded_wire_sha256': stable_sha256(result),
        **({'adoption_policy': PURPOSE_POLICY} if purpose_policy else {}),
        'origins': origins, 'authority': 'MECHANICAL_SELECTION_EXPANSION_NOT_BUSINESS_ACCEPTANCE',
        'semantic_certification': False, 'execution_allowed': False})
