"""Pure shared-fact grammar expansion into the original choice/C4 compiler.

No public dispatch, source read, receipt write, acceptance or paid correction.
Each fact is explicitly defined once. No omitted definition, role, adoption or
card operation is filled. Original replies never enter this as a repair path.
"""
import copy
from dataclasses import dataclass
from finresearch.contracts.context_choices import WIRE as LEGACY_WIRE
from finresearch.contracts.context_shared_choices import SharedFactCatalog, shared_response_model, WIRE, COMPILER, PURPOSE_COMPILER
from finresearch.contracts.metrics import stable_sha256
from finresearch.workflow.choices.context_choices import build_choice_catalog
from finresearch.workflow.evidence.context_evidence import _slice, _cells, quote_ranges
from finresearch.workflow.choices.context_choice_compiler import compile_choice_response, ChoiceCompileError


def _pointer(value):
    return str(value).replace('~', '~0').replace('/', '~1')


def _fact_catalog(context, catalog):
    raw = context['canonical_packet']
    units = {q['quote_id']: q for q in raw['quote_units']}
    identities = {}
    for identifier, number in catalog.calculations.items():
        reference = catalog.references[number.reference_choice_id]
        if reference.lifecycle != 'CURRENT' or reference.validation == 'REJECTED':
            continue
        identity = stable_sha256({'kind': 'NUMBER', 'slot': number.slot, 'reference': reference.ref.model_dump(mode='json')})
        identities[identity] = {'kind': 'NUMBER', 'canonical_choice_id': identifier,
            'alias_choice_ids': [identifier], 'exact_identity_sha256': identity}
    for identifier, source in sorted(catalog.sources.items()):
        if not source.selectable:
            continue
        anchor = source.anchor.model_dump(mode='json')
        regions = (quote_ranges(raw, units[anchor['quote_id']]) if 'quote_id' in anchor else
                   [context['projection']['payload']['source_slices'][anchor['source_slice_id']]['origin']])
        parts = [_slice(raw, r) for r in regions]
        # Exact ordered physical coordinates, source versions and joining text;
        # identical wording in another document/year/snapshot never aliases.
        coordinates = [list(_cells(s).items()) for s in parts]
        refs = [catalog.references[r].ref.model_dump(mode='json') for r in source.reference_choice_ids]
        identity = stable_sha256({'kind': 'SOURCE', 'coordinates': coordinates, 'refs': refs,
                                  'text': '\n'.join(s.text for s in parts)})
        if identity in identities:
            identities[identity]['alias_choice_ids'].append(identifier)
        else:
            identities[identity] = {'kind': 'SOURCE', 'canonical_choice_id': identifier,
                'alias_choice_ids': [identifier], 'exact_identity_sha256': identity}
    choices = {'f' + str(index): value for index, (_, value) in enumerate(sorted(identities.items()))}
    return SharedFactCatalog(canonical_catalog_sha256=catalog.digest,
        canonical_packet_sha256=stable_sha256(raw), choices=choices)


def build_fact_catalog(context):
    """Always rebuild from the existing verified C3; symbols grant no authority."""
    return _fact_catalog(context, build_choice_catalog(context))


@dataclass(frozen=True)
class CompiledSharedResponse:
    wire: dict
    provenance: dict


def _fact_payload(facts, key, definition):
    """Deterministic lowering shared by compilation and candidate observation.

    The caller still binds owner and actual selections through the original
    finite binder. Returning a payload is not a business/adoption check.
    """
    path = '/source_facts/' + _pointer(key)
    if key not in facts.choices:
        raise ChoiceCompileError('UNKNOWN_SHARED_FACT_CHOICE', path)
    selected = facts.choices[key]
    if selected.kind == 'NUMBER':
        if definition.numeric_purpose is None:
            raise ChoiceCompileError('NUMERIC_FACT_REQUIRES_EXPLICIT_PURPOSE', path + '/numeric_purpose')
        payload = {'kind': 'NUMBER', 'item_id': definition.item_id,
            'calculation_choice_id': selected.canonical_choice_id, 'purpose': definition.numeric_purpose}
    else:
        if definition.numeric_purpose is not None:
            raise ChoiceCompileError('SOURCE_FACT_CANNOT_CLAIM_NUMERIC_PURPOSE', path + '/numeric_purpose')
        payload = {'kind': 'DISCLOSURE', 'item_id': definition.item_id, 'selection': {
            'kind': 'SOURCE', 'source_choice_id': selected.canonical_choice_id, 'facet_id': None, 'role': 'CONTEXT'}}
    payload.update(relevance=definition.relevance, limitations=list(definition.limitations))
    return payload


def compile_shared_response(context, raw, *, candidate_observer=None):
    """Explicit grammar with optional raw observation; never repairs old replies."""
    response = shared_response_model(context).model_validate(raw)
    policy = (context.get('analysis_ingress') or {}).get('adoption_policy')
    if context['projection']['requested_schema'].get('x-adoption-policy') != policy:
        raise ChoiceCompileError('ADOPTION_POLICY_DIFFERS_FROM_FROZEN_SCHEMA', '/wire_contract')
    original = response.model_dump(mode='json')
    catalog = build_choice_catalog(context)
    facts = _fact_catalog(context, catalog)
    if response.catalog_sha256 != catalog.digest:
        raise ChoiceCompileError('WRONG_SELECTION_CATALOG', '/catalog_sha256')
    if response.fact_catalog_sha256 != facts.digest:
        raise ChoiceCompileError('WRONG_SHARED_FACT_CATALOG', '/fact_catalog_sha256')
    if candidate_observer is not None:
        candidate_observer(catalog, response)
    lower = copy.deepcopy(original)
    lower.pop('source_facts')
    lower.pop('fact_catalog_sha256')
    lower['wire_contract'] = LEGACY_WIRE
    mutations, references, native, paths, identities = [], {}, {}, {}, {}
    local_ids = {m.local_id for m in response.mutations if m.operation == 'CREATE'}
    if local_ids & set(facts.choices):
        raise ChoiceCompileError('LOCAL_ID_COLLIDES_WITH_FACT_SYMBOL', '/mutations')

    for key, definition in sorted(response.source_facts.items()):
        path = '/source_facts/' + _pointer(key)
        if definition.item_id not in catalog.items:
            raise ChoiceCompileError('UNKNOWN_SHARED_FACT_OWNER', path + '/item_id')
        payload = _fact_payload(facts, key, definition)
        selected = facts.choices[key]
        target_path = '/mutations/' + str(len(mutations))
        row = {'operation': definition.operation, 'reason': definition.relevance, 'payload': payload}
        if definition.operation == 'CREATE':
            identifier = 'shared-fact-' + selected.exact_identity_sha256[:32]
            row['local_id'] = identifier
            references[key] = {'kind': 'LOCAL', 'local_id': identifier}
            native[key] = {'record_id': identifier, 'version': 1, 'kind': 'PHENOMENON'}
        else:
            identifier = definition.reference_choice_id
            if identifier not in catalog.references or catalog.references[identifier].ref.kind != 'PHENOMENON':
                raise ChoiceCompileError('FACT_REVISION_REQUIRES_PHENOMENON', path + '/reference_choice_id')
            target = catalog.references[identifier].ref
            row['reference_choice_id'] = identifier
            references[key] = {'kind': 'REVISED', 'reference_choice_id': identifier}
            native[key] = dict(target.model_dump(mode='json'), version=target.version + 1)
        mutations.append(row)
        paths[target_path] = path
        paths[target_path + '/payload'] = path
        paths[target_path + '/reason'] = path + '/relevance'
        paths[target_path + '/payload/item_id'] = path + '/item_id'
        paths[target_path + '/payload/relevance'] = path + '/relevance'
        paths[target_path + '/payload/limitations'] = path + '/limitations'
        paths[target_path + '/payload/purpose'] = path + '/numeric_purpose'
        paths[target_path + '/payload/calculation_choice_id'] = path
        paths[target_path + '/payload/selection'] = path
        identities[key] = {'definition_path': path, 'exact_identity_sha256': selected.exact_identity_sha256,
            'canonical_choice_id': selected.canonical_choice_id, 'alias_choice_ids': list(selected.alias_choice_ids),
            'choice_reference': references[key], 'native_reference': native[key]}

    def rewrite(value, path, *, fact_input=False, lowered_path=None):
        lowered_path = lowered_path or path
        if isinstance(value, dict):
            if value.get('kind') == 'FACT' and set(value) == {'kind', 'fact_choice_id'}:
                key = value['fact_choice_id']
                if key not in references:
                    raise ChoiceCompileError('SOURCE_FACT_NOT_EXPLICITLY_DEFINED', path + '/fact_choice_id')
                paths[lowered_path] = path
                for field in ('/ref', '/ref/local_id', '/ref/reference_choice_id', '/local_id', '/reference_choice_id'):
                    paths[lowered_path + field] = path + '/fact_choice_id'
                ref = copy.deepcopy(references[key])
                return {'kind': 'FACT_REF', 'ref': ref} if fact_input else ref
            if set(value) == {'record_id', 'version', 'kind'} and value['record_id'] in response.source_facts:
                if value['kind'] != 'PHENOMENON' or value['version'] != 1:
                    raise ChoiceCompileError('FACT_SYMBOL_NATIVE_REFERENCE_DIFFERS', path)
                return copy.deepcopy(native[value['record_id']])
            out = {k: rewrite(v, path + '/' + _pointer(k), fact_input=k == 'fact',
                             lowered_path=lowered_path + '/' + _pointer(k)) for k, v in value.items()}
            if value.get('kind') == 'GAP' and 'affected_record_ids' in value:
                out['affected_record_ids'] = [native[v]['record_id'] if v in native else v for v in value['affected_record_ids']]
            return out
        if isinstance(value, list):
            return [rewrite(v, path + '/' + str(i), lowered_path=lowered_path + '/' + str(i)) for i, v in enumerate(value)]
        return value

    for index, mutation in enumerate(original['mutations']):
        low_path = '/mutations/' + str(len(mutations))
        raw_path = '/mutations/' + str(index)
        mutations.append(rewrite(mutation, raw_path, lowered_path=low_path))
        paths[low_path] = raw_path
    lower['mutations'] = mutations
    for field in ('items', 'needs', 'need_evaluations', 'extra_relations'):
        lower[field] = rewrite(original[field], '/' + field)

    def raw_path(path):
        prefix = max((p for p in paths if path == p or path.startswith(p + '/')), key=len, default=None)
        return paths[prefix] + path[len(prefix):] if prefix else path

    try:
        compiled = compile_choice_response(context, lower)
    except ChoiceCompileError as exc:
        raise ChoiceCompileError(exc.code, raw_path(exc.path)) from exc
    origins = []
    for origin in compiled.provenance['origins']:
        origins.append({**origin, 'lowered_path': origin['path'], 'path': raw_path(origin['path'])})
    return CompiledSharedResponse(compiled.wire, {'compiler': PURPOSE_COMPILER if policy else COMPILER, 'input_wire': WIRE,
        **({'adoption_policy': policy} if policy else {}),
        'selection_sha256': stable_sha256(original), 'catalog_sha256': catalog.digest,
        'fact_catalog_sha256': facts.digest, 'expanded_wire_sha256': stable_sha256(compiled.wire),
        'fact_identities': identities, 'lowering_paths': paths, 'origins': origins,
        'authority': 'EXPLICIT_SHARED_FACT_EXPANSION_NOT_ACCEPTANCE',
        'semantic_certification': False, 'execution_allowed': False})
