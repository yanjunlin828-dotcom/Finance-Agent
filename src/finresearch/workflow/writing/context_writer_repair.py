"""Explicit author scope and compiler input; no request registration or send.

Unchanged prose is preserved byte for byte except explicitly equal annotation
aliases. Scoped source and target C6 rules execute again; complete C6 remains
mandatory. This module cannot retrofit an old writer receipt or its freeze.
"""
import copy
import hashlib
import json

from finresearch.contracts.context_writer_repair import WriterRepairRequest, WriterRepairDelta
from finresearch.contracts.metrics import stable_sha256
from finresearch.storage.research_store_v2 import encoded, references
from finresearch.storage.session_store import UnsafeResume
from finresearch.workflow.writing.context_writer import _check_prepared, _writer_catalog, decode, validate
from finresearch.workflow.writing.context_writer_candidates import inspect_candidate, inspect_derived_view
from finresearch.workflow.writing.quality_native_writer import TOKEN, WIRE, project_paragraph
from finresearch.workflow.evidence.context_evidence import ref_key

VERSION = 'writer-repair-scope-1'
SET_FIELDS = {'claim_handles', 'applicable_claim_handles', 'required_boundary_handles',
    'qualifier_ids', 'number_slot_ids', 'evidence_ids', 'allowed_claim_handles', 'required_numbers'}


def _normalize(value, mappings, field=None):
    single = {'number_slot_id': 'numbers'}
    multiple = {'claim_handles': 'statements', 'applicable_claim_handles': 'statements',
        'allowed_claim_handles': 'statements', 'required_boundary_handles': 'boundaries', 'number_slot_ids': 'numbers'}
    if isinstance(value, dict):
        return {k: _normalize(v, mappings, k) for k, v in value.items()}
    if isinstance(value, list):
        result = [mappings.get(multiple.get(field), {}).get(v, v) if isinstance(v, str) and field in multiple
                  else _normalize(v, mappings) for v in value]
        return sorted(result, key=encoded) if field in SET_FIELDS else result
    return mappings.get(single.get(field), {}).get(value, value) if field in single else value


class _Inputs:
    def __init__(self, prepared):
        self.prepared = prepared
        handoff = _check_prepared(prepared)
        self.h = handoff.model_dump(mode='json')
        self.choices = _writer_catalog(handoff)
        self.packet = prepared.packet.model_dump(mode='json')
        self.archive = prepared.context_artifact['archive']
        self.units = {u['company_id'] + ':' + u['item_id']: u for u in self.h['writing_units']}
        self.records = {ref_key(r['ref']): r for r in self.archive['records'] if r['lifecycle'] == 'CURRENT'}
        self.numbers = {}
        for claim in self.h['catalog']['statements'].values():
            for number in claim['number_slots']:
                name = number['number_slot_id']
                if name in self.numbers and self.numbers[name] != number:
                    raise UnsafeResume('Writer number identity has conflicting meanings')
                self.numbers[name] = number

    def selection(self, body):
        projected, pairs, slots, boundaries = project_paragraph(self.prepared.packet, body, self.choices)
        from finresearch.contracts.quality_v1 import ArticleParagraphQuality
        ArticleParagraphQuality.model_validate(projected)
        items = {c + ':' + i for c, i in pairs}
        owners = set(items)
        has_content = any(s['kind'] in {'PROSE', 'NUMBER', 'QUOTE'} for s in projected['segments'])
        quotes = {m.group(2) for m in TOKEN.finditer(body['text']) if m.group(1) == 'quote'}
        for handle in boundaries:
            boundary = self.h['catalog']['boundaries'][handle]
            # Local qualifiers do not grant a factual paragraph permission to
            # edit every question to which the generic policy could apply.
            if not has_content:
                if boundary['applicable_claim_handles']:
                    for claim_handle in boundary['applicable_claim_handles']:
                        claim = self.h['catalog']['statements'][claim_handle]
                        items.add(claim['company_id'] + ':' + claim['item_id'])
                else:
                    owners.update(k for k, unit in self.units.items()
                        if (not boundary['company_ids'] or unit['company_id'] in boundary['company_ids'])
                        and (not boundary['item_ids'] or unit['item_id'] in boundary['item_ids']))
        owners.update(items)
        return projected, items, owners, slots, boundaries, quotes

    def descriptor(self, data, row, mappings):
        paths = [row['source_path'], *row['dependency_paths']]
        bodies = [data['paragraphs'][int(p.rsplit('/', 1)[1])] for p in sorted(set(paths), key=lambda p: int(p.rsplit('/', 1)[1]))]
        selected = [self.selection(b) for b in bodies]
        items = set().union(*(v[1] for v in selected))
        boundaries = set().union(*(v[4] for v in selected))
        quote_handles = set().union(*(v[5] for v in selected))
        claims = {key: value for key, value in self.h['catalog']['statements'].items()
            if value['company_id'] + ':' + value['item_id'] in items}
        units = [{k: v for k, v in self.units[item].items() if k != 'accepted_commit_id'} for item in sorted(items)]
        numbers = {s['number_slot_id']: s for c in claims.values() for s in c['number_slots']}
        boundaries.update(b for c in claims.values() for b in c['required_boundary_handles'])
        qualifiers = {q for c in claims.values() for q in c['qualifier_ids']}
        qualifiers.update(q for b in boundaries for q in self.h['catalog']['boundaries'][b]['qualifier_ids'])
        qualifiers.update(q for unit in units for q in unit['qualifier_ids'])
        sources = {s for c in claims.values() for s in c['evidence_ids']}
        sources.update(s for unit in units for s in unit['evidence_ids'])
        sources.update(s for n in numbers.values() for s in n.get('source_ids', []))
        sources.update(self.h['catalog']['quotes'][q]['evidence_id'] for q in quote_handles)
        source_view = {s: self.h['source_directory'][s] for s in sorted(sources)}
        text_ids = set()
        def texts(value):
            if isinstance(value, dict):
                for v in value.values(): texts(v)
            elif isinstance(value, list):
                for v in value: texts(v)
            elif isinstance(value, str) and value in self.h['text_directory']:
                text_ids.add(value)
        texts(source_view)
        from finresearch.workflow.analysis.context_fulfillment import accepted_closure
        refs = [r.model_dump(mode='json') for r in references([*units, *claims.values()])]
        reached = accepted_closure(refs, self.records, self.archive['relations'])
        records = [{k: r[k] for k in ('ref', 'payload', 'lifecycle', 'validation')} for _, r in sorted(reached.items())]
        obligation_view = {}
        parents = {unit['parent_requirement_id'] for unit in units}
        for field in ('numbers', 'derived_amounts', 'explanations'):
            obligation_view[field] = [o for o in self.h['obligations'].get(field, [])
                if o['company_id'] + ':' + str(o.get('item_id')) in items
                or o.get('item_id') is None and o.get('parent_requirement_id') in parents]
        for field in ('prohibition', 'explanation_policy'):
            if field in self.h['obligations']: obligation_view[field] = self.h['obligations'][field]
        plan = {k: v for k, v in self.archive['spec'].items() if k != 'task_id'}
        result = {'paragraph_projections': [v[0] for v in selected], 'plan': plan,
            'protocol': self.archive['protocol'], 'writing_units': units, 'records': records,
            'statements': {mappings.get('statements', {}).get(k, k): v for k, v in claims.items()},
            'numbers': {mappings.get('numbers', {}).get(k, k): v for k, v in numbers.items()},
            'boundaries': {mappings.get('boundaries', {}).get(k, k): self.h['catalog']['boundaries'][k] for k in sorted(boundaries)},
            'qualifiers': {q: self.h['catalog']['qualifiers'][q] for q in sorted(qualifiers)},
            'quotes': {mappings.get('quotes', {}).get(k, k): self.h['catalog']['quotes'][k] for k in sorted(quote_handles)},
            'sources': source_view, 'texts': {t: self.h['text_directory'][t] for t in sorted(text_ids)},
            'required_numbers': sorted(set(self.h['catalog']['required_number_slot_ids']) & set(numbers)),
            'obligations': obligation_view}
        result['required_numbers'] = [mappings.get('numbers', {}).get(n, n) for n in result['required_numbers']]
        return _normalize(result, mappings)


def _rewrite(body, mappings):
    result = copy.deepcopy(body)
    def marker(match):
        kind, name = match.groups()
        field = {'claim': 'statements', 'boundary': 'boundaries', 'quote': 'quotes', 'number': 'numbers'}[kind]
        if kind == 'number':
            identifier, places = name.rsplit(':', 1)
            name = mappings.get(field, {}).get(identifier, identifier) + ':' + places
        else:
            name = ','.join(mappings.get(field, {}).get(part, part) for part in name.split(','))
        return '{{' + kind + ':' + name + '}}'
    result['text'] = TOKEN.sub(marker, result['text'])
    return result


def _verify_maps(before, after, maps):
    for field, mapping in maps.items():
        source = before.numbers if field == 'numbers' else before.h['catalog'][field]
        target = after.numbers if field == 'numbers' else after.h['catalog'][field]
        images = [mapping.get(old, old) for old in source]
        if len(set(images)) != len(images):
            raise ValueError('Author annotation rebinding must not merge independent choices')
        for old, new in mapping.items():
            if old not in source or new not in target or _normalize(source[old], maps) != _normalize(target[new], {}):
                raise ValueError('Annotation rebinding changes its actual source/number/claim/qualifier meaning')


def build_scope(request, candidate, source_prepared, source_receipt, target_prepared):
    request = WriterRepairRequest.model_validate(request)
    if (request.source_candidate_id != candidate['candidate_id'] or request.source_candidate_sha256 != stable_sha256(candidate)
            or request.target_identity != target_prepared.identity
            or request.target_handoff_sha256 != stable_sha256(target_prepared.context_artifact)):
        raise UnsafeResume('Author repair requires its exact source candidate and actual target C5/identity')
    report = inspect_candidate(candidate, source_prepared, source_receipt)
    if not report['header_eligible']:
        raise ValueError('An untrusted writer envelope cannot provide repair content')
    source = candidate['parsed_response']
    roots = {r['source_path']: r for r in report['paragraphs']}
    actions = {d.source_path: d for d in request.dispositions}
    if set(actions) != set(roots):
        raise ValueError('Author repair must explicitly account for every original paragraph')
    before, after = _Inputs(source_prepared), _Inputs(target_prepared)
    if {k: v for k, v in before.archive['spec'].items() if k != 'task_id'} != {k: v for k, v in after.archive['spec'].items() if k != 'task_id'}:
        raise ValueError('Author repair cannot replace the original question or scope')
    maps = request.handle_rebindings
    _verify_maps(before, after, maps)
    target_view = {'wire_contract': WIRE, 'final_revision': target_prepared.packet.final_revision,
        'final_packet_sha256': target_prepared.identity.packet_sha256,
        'paragraphs': [_rewrite(body, maps) if actions['/paragraphs/' + str(i)].action == 'PRESERVE' else copy.deepcopy(body)
            for i, body in enumerate(source['paragraphs'])]}
    target_report = inspect_derived_view(target_prepared, target_view)
    targets = {r['source_path']: r for r in target_report['paragraphs']}
    protected, editable, removed = [], [], []
    for path, row in roots.items():
        action = actions[path]
        body = source['paragraphs'][int(path.rsplit('/', 1)[1])]
        identifier = body.get('paragraph_id') if isinstance(body, dict) else None
        if action.action == 'REPLACE':
            identifier = action.replacement_paragraph_id or identifier
            if not isinstance(identifier, str) or not identifier:
                raise ValueError('A malformed paragraph identity needs its explicit replacement identity')
        slot = {'source_path': path, 'paragraph_id': identifier, 'source_body_sha256': stable_sha256(body),
            'allowed_item_keys': list(action.allowed_item_keys)}
        if action.action == 'PRESERVE':
            if row['status'] != 'PARAGRAPH_RULES_PASSED' or targets[path]['status'] != 'PARAGRAPH_RULES_PASSED':
                raise ValueError('Only actually checked source and target paragraphs can be retained: ' + path)
            dependencies = row['dependency_paths']
            if any(actions[p].action != 'PRESERVE' for p in dependencies) or targets[path]['dependency_paths'] != dependencies:
                raise ValueError('A retained paragraph depends on an edited/removed/changed boundary: ' + path)
            old_inputs = before.descriptor(source, row, maps)
            new_inputs = after.descriptor(target_view, targets[path], {})
            if old_inputs != new_inputs:
                raise ValueError('Retained paragraph resolved inputs/meaning changed: ' + path)
            kept = target_view['paragraphs'][int(path.rsplit('/', 1)[1])]
            protected.append({**slot, 'target_body': kept, 'dependency_paths': dependencies,
                'target_input_sha256': stable_sha256(new_inputs)})
        else:
            if not set(action.allowed_item_keys) <= set(after.units):
                raise ValueError('Author edit owners are outside the actual company/question scope')
            (editable if action.action == 'REPLACE' else removed).append(slot)
    ids = [s['paragraph_id'] for s in [*protected, *editable]]
    if len(set(ids)) != len(ids):
        raise ValueError('Repair must explicitly resolve duplicate retained/replacement identities')
    for addition in request.additions:
        if addition.paragraph_id in ids or not set(addition.allowed_item_keys) <= set(after.units):
            raise ValueError('Added paragraphs need fresh identities and actual question owners')
    value = {'contract_revision': VERSION, 'request': request.model_dump(mode='json'),
        'source_binding': candidate['binding'], 'source_report_sha256': stable_sha256(report),
        'target_identity': target_prepared.identity.model_dump(mode='json'),
        'target_handoff_sha256': stable_sha256(target_prepared.context_artifact),
        'protected': protected, 'editable': editable, 'removed': removed,
        'execution_allowed': False, 'request_registered': False, 'formal_acceptance_granted': False}
    return {'scope_id': 'writer-repair-scope-' + stable_sha256(value)[:40], **value}


def _checked_paragraph(inputs, body, identifier, allowed):
    if body.get('paragraph_id') != identifier:
        raise ValueError('Author delta changes its frozen paragraph identity')
    owners = inputs.selection(body)[2]
    if not owners or not owners <= set(allowed):
        raise ValueError('Author paragraph has no valid owner in its frozen scope')
    return copy.deepcopy(body)


def check_delta(scope, target_prepared, raw_text):
    """Cheap shape/declared-scope check; not original-scope authentication."""
    static = {k: v for k, v in scope.items() if k != 'scope_id'}
    if (scope['scope_id'] != 'writer-repair-scope-' + stable_sha256(static)[:40]
            or scope['target_identity'] != target_prepared.identity.model_dump(mode='json')
            or scope['target_handoff_sha256'] != stable_sha256(target_prepared.context_artifact)):
        raise UnsafeResume('Author delta requires its exact target and frozen scope')
    request = WriterRepairRequest.model_validate(scope['request'])
    if len(raw_text.encode('utf8')) > request.limits.maximum_delta_utf8_bytes:
        raise ValueError('Author delta exceeds the frozen byte cap')
    from finresearch.workflow.analysis.context_analysis import _strict_json
    delta = WriterRepairDelta.model_validate(_strict_json(raw_text))
    editable = {s['source_path']: s for s in scope['editable']}
    removed = {s['source_path'] for s in scope['removed']}
    additions = {a.paragraph_id: a for a in request.additions}
    if (delta.scope_id != scope['scope_id'] or set(delta.replacements) != set(editable)
            or len(set(delta.removed_paths)) != len(delta.removed_paths) or set(delta.removed_paths) != removed):
        raise ValueError('Author delta must obey exactly its frozen replacement/removal scope')
    after = _Inputs(target_prepared)
    for path, body in delta.replacements.items():
        _checked_paragraph(after, body, editable[path]['paragraph_id'], editable[path]['allowed_item_keys'])
    seen = set()
    for body in delta.additions:
        identifier = body.get('paragraph_id')
        if not isinstance(identifier, str) or identifier in seen or identifier not in additions:
            raise ValueError('Author delta adds an undeclared or duplicate paragraph')
        seen.add(identifier)
        _checked_paragraph(after, body, identifier, additions[identifier].allowed_item_keys)
    return {'scope_and_shape_passed': True, 'full_response_accepted': False, 'execution_allowed': False,
        'delta': delta.model_dump(mode='json')}


def compose(scope, candidate, source_prepared, source_receipt, target_prepared, raw_text):
    checked_delta = check_delta(scope, target_prepared, raw_text)
    if build_scope(scope['request'], candidate, source_prepared, source_receipt, target_prepared) != scope:
        raise UnsafeResume('Author scope differs from its original reconstruction')
    delta = WriterRepairDelta.model_validate(checked_delta['delta'])
    editable = {s['source_path']: s for s in scope['editable']}
    removed = {s['source_path'] for s in scope['removed']}
    after = _Inputs(target_prepared)
    result = {'wire_contract': WIRE, 'final_revision': target_prepared.packet.final_revision,
        'final_packet_sha256': target_prepared.identity.packet_sha256, 'paragraphs': []}
    protected = {s['source_path']: s for s in scope['protected']}
    origins, paths = [], {}
    for index, body in enumerate(candidate['parsed_response']['paragraphs']):
        path = '/paragraphs/' + str(index)
        if path in removed: continue
        kept = path in protected
        slot = protected[path] if kept else editable[path]
        target = copy.deepcopy(slot['target_body']) if kept else copy.deepcopy(delta.replacements[path])
        output_path = '/paragraphs/' + str(len(result['paragraphs']))
        result['paragraphs'].append(target); paths[output_path] = path
        origins.append({'output_path': output_path, 'source_path': path, 'source_body_sha256': stable_sha256(body),
            'body_sha256': stable_sha256(target), 'operation': 'INHERITED_EXPLICIT_ANNOTATIONS' if kept else 'DELTA_REPLACE'})
    for body in delta.additions:
        result['paragraphs'].append(copy.deepcopy(body))
        origins.append({'output_path': '/paragraphs/' + str(len(result['paragraphs']) - 1), 'source_path': None,
            'source_body_sha256': None, 'body_sha256': stable_sha256(body), 'operation': 'DELTA_ADD'})
    report = inspect_derived_view(target_prepared, result)
    rows = {r['source_path']: r for r in report['paragraphs']}
    protected_checks = []
    for output_path, path in paths.items():
        if path not in protected: continue
        row, frozen = rows[output_path], protected[path]
        dependencies = [paths.get(p) for p in row['dependency_paths']]
        if (row['status'] != 'PARAGRAPH_RULES_PASSED' or dependencies != frozen['dependency_paths']
                or stable_sha256(after.descriptor(result, row, {})) != frozen['target_input_sha256']):
            raise ValueError('Composition changes a retained paragraph or its actual dependency scope: ' + path)
        protected_checks.append({'source_path': path, 'output_path': output_path, 'passed': True})
    return {'scope_id': scope['scope_id'], 'input_origin': 'DERIVED_WRITER_COMPILER_INPUT_NOT_SUPPLIER_REPLY',
        'raw_delta_text': raw_text, 'raw_delta_sha256': hashlib.sha256(raw_text.encode('utf8')).hexdigest(),
        'composed_response': result, 'origins': origins, 'removed_paths': sorted(removed), 'protected_checks': protected_checks,
        'full_response_accepted': False, 'execution_allowed': False, 'request_registered': False}


def preview(scope, candidate, source_prepared, source_receipt, target_prepared, raw_text):
    composed = compose(scope, candidate, source_prepared, source_receipt, target_prepared, raw_text)
    draft, projection = decode(target_prepared, encoded(composed['composed_response']))
    result = validate(target_prepared, draft)
    return {'composition': composed, 'draft': draft.model_dump(mode='json'), 'projection': projection,
        'original_complete_c6': result, 'full_c6_preview_passed': result['accepted'],
        'formal_acceptance_granted': False, 'execution_allowed': False}


def build_request(scope, candidate, source_prepared, source_receipt, target_prepared):
    """Construct measurable delta messages without registering a new request."""
    if build_scope(scope['request'], candidate, source_prepared, source_receipt, target_prepared) != scope:
        raise UnsafeResume('Author request requires its exactly reconstructed scope')
    base = target_prepared.messages
    marker = '\n严格JSON schema：'
    if len(base) != 2 or [m['role'] for m in base] != ['system', 'user'] or marker not in base[0]['content']:
        raise UnsafeResume('Author repair requires its actual two-message base representation')
    instructions, schema_text = base[0]['content'].rsplit(marker, 1)
    schema = json.loads(schema_text)
    if stable_sha256(schema) != target_prepared.identity.schema_sha256:
        raise UnsafeResume('Author base output schema differs from its frozen identity')
    paragraph_schema = schema['properties']['paragraphs']['items']
    replacements = {s['source_path']: {'allOf': [copy.deepcopy(paragraph_schema),
        {'properties': {'paragraph_id': {'const': s['paragraph_id']}}, 'required': ['paragraph_id']}]}
        for s in scope['editable']}
    addition_ids = [a['paragraph_id'] for a in scope['request']['additions']]
    delta_schema = {'type': 'object', 'additionalProperties': False,
        'required': ['wire_contract', 'scope_id', 'replacements', 'removed_paths', 'additions'],
        'properties': {'wire_contract': {'const': 'CONTEXT_WRITER_DELTA_1'}, 'scope_id': {'const': scope['scope_id']},
            'replacements': {'type': 'object', 'additionalProperties': False, 'properties': replacements, 'required': list(replacements)},
            'removed_paths': {'type': 'array', 'uniqueItems': True, 'minItems': len(scope['removed']),
                'maxItems': len(scope['removed']),
                'items': {'enum': [s['source_path'] for s in scope['removed']]} if scope['removed'] else False},
            'additions': {'type': 'array', 'maxItems': len(addition_ids), 'items': {'allOf': [copy.deepcopy(paragraph_schema),
                {'properties': {'paragraph_id': {'enum': addition_ids} if addition_ids else False}}]}}}}
    if '$defs' in schema: delta_schema['$defs'] = copy.deepcopy(schema['$defs'])
    original = candidate['parsed_response']['paragraphs']
    payload = {'wire_contract': 'CONTEXT_WRITER_REPAIR_REQUEST_1', 'scope_id': scope['scope_id'],
        'base_semantic_instructions': instructions, 'base_task_view': json.loads(base[1]['content']),
        'protected_content': scope['protected'],
        'editable_roots': [{**s, 'previous_source_body': original[int(s['source_path'].rsplit('/', 1)[1])]}
            for s in scope['editable']], 'removed_roots': scope['removed'],
        'additions': scope['request']['additions'], 'reason': scope['request']['reason']}
    system = ('你正在按明确冻结范围修订作者段落。仅输出CONTEXT_WRITER_DELTA_1，遵守末尾输出schema。'
        'base_task_view和base_semantic_instructions保留原已接受C5、来源、数量和完整文章义务；原完整格式仅是最终编译目标。'
        'protected_content由程序继承，不要重写。replacements逐一使用指定路径、paragraph_id和allowed_item_keys；'
        '新增和删除只能采用明示清单。边界组的潜在适用范围不能扩大本段编辑权限。'
        '只使用实际交付目录中的命题、数字槽、原文和限定，不补造因果、事实、未知选择或资金授权。'
        '程序保留原增量原文并重验保护依赖及完整C6；本次局部输出不代表文章已经接受或发布。')
    messages = [{'role': 'system', 'content': system + marker + encoded(delta_schema)},
        {'role': 'user', 'content': encoded(payload)}]
    from finresearch.workflow.projection.analysis_packets import measure_messages
    from finresearch.contracts.analysis_v2 import ContextLimits
    measurement = measure_messages(messages, ContextLimits.model_validate(target_prepared.context_artifact['projection']['limits']))
    if not measurement['fits']:
        raise ValueError('Complete author repair input exceeds its original message envelope')
    result = {'scope_id': scope['scope_id'], 'messages': messages, 'schema': delta_schema,
        'prompt_sha256': stable_sha256(messages), 'schema_sha256': stable_sha256(delta_schema), 'measurement': measurement,
        'base_message_reconstruction': {'schema_marker': marker, 'base_schema': schema,
            'base_messages_sha256': stable_sha256(base)},
        'maximum_output_tokens': scope['request']['limits']['maximum_output_tokens'],
        'maximum_response_utf8_bytes': scope['request']['limits']['maximum_delta_utf8_bytes'],
        'request_registered': False, 'execution_allowed': False, 'network_send': False}
    return {'request_id': 'writer-delta-request-' + stable_sha256(result)[:40], **result}
