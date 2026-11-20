"""Explicit derived repair input and original C4 preview, never a receipt or CAS.

Both complete original input and the exact delta remain inspectable. Dependency
selection is shared with candidate checking; this module does not invent another
closure rule, financial validator, sender or budget authority.
"""
import copy
import hashlib
import json
from types import SimpleNamespace

from finresearch.contracts.context_repair import RepairDelta
from finresearch.contracts.metrics import stable_sha256
from finresearch.contracts.quality_v1 import AnalysisPacketQuality
from finresearch.storage.research_store_v2 import encoded
from finresearch.storage.session_store import UnsafeResume
from finresearch.workflow.candidates.context_repair import build_scope, check_delta_scope
from finresearch.workflow.candidates.context_revisions import _inventory, _parts, _value, _pointer

VERSION = 'context-repair-compiler-1'


def _bound_scope(scope, candidate, proof, context):
    if json.loads(encoded(build_scope(scope['request'], candidate, proof, context))) != scope:
        raise UnsafeResume('Repair scope differs from its original candidate and actual target reconstruction')


def build_delta_request(frozen, candidate, proof, context, *, observed_at):
    """Construct exact partial-reply messages, without registering or sending.

    A future managed ingress must attest the stored freeze and bind these bytes
    as its actual prompt/schema before invoking the original call budget.
    """
    scope = frozen['scope']
    _bound_scope(scope, candidate, proof, context)
    content = {k: v for k, v in frozen.items() if k != 'freeze_id'}
    if frozen['freeze_id'] != 'repair-freeze-' + stable_sha256(content)[:40]:
        raise UnsafeResume('Repair request requires the original frozen preparation')
    if not frozen['frozen_at'] <= observed_at < frozen['expires_at'] or not frozen['resource_check']['fits_snapshot']:
        raise ValueError('Repair request is outside its frozen time/resource boundary')
    rows = {row['unit_id']: row for row in proof['units']}
    from finresearch.workflow.candidates.context_candidates import assess_candidate
    assessments = {r.unit_id: r for r in assess_candidate(candidate).units}
    def source_issues(identifier):
        row = assessments[identifier]
        affected = {identifier, *row.blocking_unit_ids}
        return [{'source_path': u.json_path, 'failure_paths': list(u.own_failure_paths),
                 'failure_codes': list(u.own_failure_codes)}
                for key, u in assessments.items() if key in affected and u.own_failure_paths]
    raw = candidate.parsed_response.model_dump(mode='json')
    base_messages = context['projection']['messages']
    if len(base_messages) != 2 or [m['role'] for m in base_messages] != ['system', 'user']:
        raise UnsafeResume('Repair requires the original two-message C3 representation')
    marker = next((m for m in ('\n输出schema：', '\n严格JSON schema：') if m in base_messages[0]['content']), None)
    if marker is None:
        raise UnsafeResume('Repair cannot identify the actual bound base output schema')
    base_instructions, schema_text = base_messages[0]['content'].rsplit(marker, 1)
    if json.loads(schema_text) != context['projection']['schema']:
        raise UnsafeResume('Repair base output schema differs from its actual original message')
    instructions = (
        '你正在执行一次明确范围的局部修订。只返回符合response_schema的CONTEXT_ANALYSIS_DELTA_1 JSON。'
        'base_task_view完整保留原资料工作视图，base_semantic_instructions保留原研究规则；'
        '其中的完整回复格式说明仅指最终编译目标，不是本次输出格式。response_schema为本系统消息末尾的输出schema。'
        'protected_content由程序继承，不要重写。只填写editable_roots中逐一指定的替换；删除与新增只能遵守明示范围。'
        '替换内容只能归属于editable_item_ids中的问项；新增内容还须遵守各自allowed_item_ids。'
        '保留数字、单位、主体、期间、反证与因果限定。源回复错误不能作为事实依据，依据只来自实际交付的资料。'
        '修订后程序会重验受保护依赖及全部必需要求；不得把局部格式通过当作研究已接受。')
    payload = {'wire_contract': 'CONTEXT_REPAIR_REQUEST_1', 'scope_id': scope['scope_id'],
        'base_task_view': json.loads(base_messages[1]['content']),
        'base_semantic_instructions': base_instructions,
        'protected_content': [{k: r[k] for k in ('unit_id', 'section', 'target_key', 'target_body', 'dependency_root_ids')}
                              for r in scope['protected']],
        'editable_roots': [{**r, 'previous_source_body': copy.deepcopy(_value(raw, r['source_path'])),
            'source_check_status': rows.get(r['unit_id'], {}).get('source_check_status', 'UNSUPPORTED_SCOPE'),
            'source_check_errors': rows.get(r['unit_id'], {}).get('errors', []),
            'source_choice_failures': source_issues(r['unit_id'])} for r in scope['editable']],
        'removed_roots': copy.deepcopy(scope['removed']), 'additions': scope['request']['additions'],
        'editable_item_ids': scope['editable_item_ids'],
        'reason': scope['request']['reason']}
    messages = [{'role': 'system', 'content': instructions + '\n输出schema：' + encoded(scope['delta_schema'])},
                {'role': 'user', 'content': encoded(payload)}]
    from finresearch.workflow.projection.analysis_packets import measure_messages
    from finresearch.contracts.analysis_v2 import ContextLimits
    measurement = measure_messages(messages, ContextLimits.model_validate(context['context_policy']))
    if not measurement['fits']:
        raise ValueError('Complete repair request exceeds the original message envelope')
    request = {'contract_revision': 'context_repair_request_1', 'compiler': VERSION,
        'scope_id': scope['scope_id'], 'freeze_id': frozen['freeze_id'],
        'base_identity': scope['target_base_identity'], 'base_context_sha256': stable_sha256(context),
        'messages': messages, 'schema': copy.deepcopy(scope['delta_schema']), 'measurement': measurement,
        'prompt_sha256': stable_sha256(messages), 'schema_sha256': stable_sha256(scope['delta_schema']),
        'maximum_output_tokens': scope['request']['limits']['maximum_output_tokens'],
        'base_message_reconstruction': {'schema_marker': marker,
            'base_schema_sha256': stable_sha256(context['projection']['schema']),
            'base_messages_sha256': stable_sha256(base_messages)},
        'actual_request_constructed': True, 'request_registered': False,
        'network_send': False, 'execution_allowed': False}
    return {'request_id': 'repair-request-' + stable_sha256(request)[:40], **request}


def compose_delta(scope, candidate, proof, context, raw_text):
    """Compose explicit roots and recheck protected native dependency signatures.

    The result is labelled DERIVED_COMPILER_INPUT. It cannot be passed off as an
    original supplier reply, a candidate captured from a receipt, or acceptance.
    """
    _bound_scope(scope, candidate, proof, context)
    check_delta_scope(scope, context, raw_text)
    from finresearch.workflow.analysis.context_analysis import _strict_json
    delta = RepairDelta.model_validate(_strict_json(raw_text))
    roots, _ = _inventory(candidate)
    old = candidate.parsed_response.model_dump(mode='json')
    slots = {r['unit_id']: r for field in ('protected', 'editable', 'removed') for r in scope[field]}
    kept = {r['unit_id'] for r in scope['protected']}
    removed = {r['unit_id'] for r in scope['removed']}
    rows = {r['unit_id']: r for r in proof['units']}
    reviewed = [rows[key]['derived_target_view']['reviewed_reference_choice_ids'] for key in kept]
    if not reviewed or any(value != reviewed[0] for value in reviewed[1:]):
        raise UnsafeResume('Protected scopes disagree on the explicitly rebound review list')
    from finresearch.workflow.choices.context_choices import build_choice_catalog
    catalog = build_choice_catalog(context)
    result = {'wire_contract': old['wire_contract'], 'contract_revision': old['contract_revision'],
        'catalog_sha256': catalog.digest, 'reviewed_reference_choice_ids': copy.deepcopy(reviewed[0]),
        'mutations': [], 'items': [], 'needs': [], 'need_evaluations': [], 'extra_relations': []}
    if 'source_facts' in old:
        from finresearch.workflow.choices.context_shared_choices import build_fact_catalog
        result.update(source_facts={}, fact_catalog_sha256=build_fact_catalog(context).digest)
    origins, paths = [], {}

    def put(section, key, body):
        if section == 'source_facts':
            if key in result[section]:
                raise ValueError('Composition cannot overwrite a fact symbol')
            result[section][key] = copy.deepcopy(body)
            return '/' + section + '/' + _pointer(key)
        path = '/' + section + '/' + str(len(result[section]))
        result[section].append(copy.deepcopy(body))
        return path

    # Preserve original array order; lexical /mutations/10 sorting would change
    # the native scoped input even though the explicit root bodies stayed equal.
    by_path = {u.json_path: identifier for identifier, u in roots.items()}
    for section in ('source_facts', 'mutations', 'items', 'needs', 'need_evaluations', 'extra_relations'):
        if section not in old:
            continue
        for key in old[section] if isinstance(old[section], dict) else range(len(old[section])):
            identifier = by_path['/' + section + '/' + _pointer(key)]
            if identifier in removed:
                continue
            slot = slots[identifier]
            inherited = identifier in kept
            body = slot['target_body'] if inherited else delta.replacements[identifier]
            path = put(section, slot['target_key'], body)
            paths[path] = identifier
            origins.append({'output_path': path, 'body_sha256': stable_sha256(body),
                'operation': 'INHERITED_EXPLICIT_REBIND' if inherited else 'DELTA_REPLACE',
                'source_unit_id': identifier, 'source_path': slot['source_path'],
                'source_body_sha256': slot['source_body_sha256'],
                'delta_path': None if inherited else '/replacements/' + _pointer(identifier)})
    for index, addition in enumerate(delta.additions):
        path = put(addition.section, addition.key, addition.body)
        origins.append({'output_path': path, 'body_sha256': stable_sha256(addition.body),
            'operation': 'DELTA_ADD', 'source_unit_id': None, 'source_path': None,
            'source_body_sha256': None, 'delta_path': '/additions/' + str(index) + '/body'})
    from finresearch.workflow.choices.context_choice_compiler import validate_choice_shape
    from finresearch.contracts.context_shared_choices import shared_response_model
    response = validate_choice_shape(result, model=shared_response_model(context)) if 'source_facts' in result else validate_choice_shape(result)
    from finresearch.workflow.candidates.context_candidates import choice_dependency_graph
    from finresearch.workflow.candidates.context_candidate_validation import scope_selector, scope_view
    from finresearch.workflow.candidates.context_reuse import _inputs, _Choices
    from finresearch.workflow.projection.context_projection import candidate_projection_checks
    from finresearch.contracts.research_v2 import PacketIdentity
    prepared = SimpleNamespace(packet=AnalysisPacketQuality.model_validate(context['canonical_packet']),
        identity=PacketIdentity.model_validate(scope['target_base_identity']))
    prepared.operation_id = 'analysis-' + prepared.identity.packet_sha256[:32]
    protected_checks = []
    with candidate_projection_checks():
        units, actions, ambiguous = choice_dependency_graph(context, catalog, response, 'derived-repair-' + stable_sha256(result)[:40])
        if ambiguous:
            raise ValueError('Composition has ambiguous local identities or lifecycle actions')
        graph = {u.unit_id: u for u in units}
        graph_roots = {key: u for key, u in graph.items() if len(u.json_path.split('/')) == 3}
        locations = {u.json_path: u for u in graph_roots.values()}
        choices = _Choices(context)
        closures = {mode: scope_selector(result, units, actions, catalog, prepared.packet, item_mode=mode) for mode in (False, True)}
        for slot in scope['protected']:
            output_path = next(p for p, identifier in paths.items() if identifier == slot['unit_id'])
            root = locations[output_path]
            mode = slot['section'] == 'items'
            selected_ids = closures[mode](root)
            selected = sorted((graph[key] for key in selected_ids), key=lambda u: u.json_path)
            dependency_roots = [u for u in selected if u.unit_id in graph_roots]
            actual_roots = {paths.get(u.json_path) for u in dependency_roots}
            if actual_roots != set(slot['dependency_root_ids']):
                raise ValueError('Repair changes a protected dependency scope: ' + slot['source_path'])
            if any(u.unresolved_declarations or any(c.status == 'FAIL' for c in u.checks) for u in selected):
                raise ValueError('Repair invalidates protected explicit choices: ' + slot['source_path'])
            view, _ = scope_view(result, root, selected, graph_roots, item_mode=mode)
            signature, _, _, _ = _inputs(prepared, context, view, mode, choices)
            if signature != slot['target_input_sha256']:
                raise ValueError('Repair changes protected native content or inputs: ' + slot['source_path'])
            protected_checks.append({'source_unit_id': slot['unit_id'], 'output_path': output_path,
                'native_input_sha256': signature, 'dependency_scope_unchanged': True})
    content = {'contract_revision': 'context_repair_composition_1', 'compiler': VERSION,
        'authority': 'DERIVED_COMPILER_INPUT_NOT_SUPPLIER_REPLY', 'scope_id': scope['scope_id'],
        'source': scope['source'], 'target_base_identity': scope['target_base_identity'],
        'target_context_sha256': stable_sha256(context),
        'delta_raw_text': raw_text, 'delta_raw_sha256': hashlib.sha256(raw_text.encode('utf8')).hexdigest(),
        'composed_response': result, 'composed_response_sha256': stable_sha256(result), 'origins': origins,
        'removed_roots': copy.deepcopy(scope['removed']), 'protected_checks': protected_checks,
        'reviewed_choices_origin': 'ORIGINAL_SOURCE_REVIEW_LIST_WITH_EXPLICIT_VERIFIED_REBINDINGS',
        'catalog_headers_origin': 'CURRENT_TARGET_CATALOGS', 'composition_executed': True,
        'full_c4_preview_passed': False, 'formal_acceptance_granted': False, 'execution_allowed': False}
    return {'composition_id': 'repair-composition-' + stable_sha256(content)[:40], **content}


def preview_repair(scope, candidate, proof, context, raw_text):
    """Run the original full C4 on derived input; no original receipt or CAS write."""
    composition = compose_delta(scope, candidate, proof, context, raw_text)
    from finresearch.contracts.research_v2 import PacketIdentity
    from finresearch.workflow.analysis.context_analysis import replay_context
    prepared = SimpleNamespace(packet=AnalysisPacketQuality.model_validate(context['canonical_packet']),
        identity=PacketIdentity.model_validate(scope['target_base_identity']))
    prepared.operation_id = 'analysis-' + prepared.identity.packet_sha256[:32]
    canonical, mapping, proof = replay_context(prepared, context, encoded(composition['composed_response']))
    return {'contract_revision': 'context_repair_c4_preview_1', 'composition': composition,
        'canonical_response': canonical.model_dump(mode='json'), 'normalization_map': list(mapping),
        'original_c4_proof': proof.model_dump(mode='json'), 'full_c4_preview_passed': True,
        'authority': 'PURE_ORIGINAL_C4_PREVIEW_NOT_RECEIPT_OR_CAS_ACCEPTANCE',
        'formal_acceptance_granted': False, 'execution_allowed': False}
