"""Role-specific messages; complete checking projections stay in the archive.

Only explicit audit fields or verified duplicate objects are detached. Source
text/ranges, current and stale records, needs, counterevidence, numeric slots
and local writing obligations are not summarized or truncated.
"""
import copy
import json

from finresearch.contracts.metrics import stable_sha256
from finresearch.storage.research_store_v2 import encoded

VERSION = 'CONTEXT_ROLE_VIEW_1'
SCHEMA_KEY = 'x-role-view'
WRITER_TEXT_SCHEMA_KEY = 'x-share-writer-text'
LEGACY_CHOICE_VERSION = 'CONTEXT_CHOICE_ROLE_VIEW_1'
CHOICE_VERSION = 'CONTEXT_CHOICE_ROLE_VIEW_2'
LEGACY_SHARED_CHOICE_VERSION = 'CONTEXT_SHARED_CHOICE_ROLE_VIEW_1'
SHARED_CHOICE_VERSION = 'CONTEXT_SHARED_CHOICE_ROLE_VIEW_2'
CHOICE_SCHEMA_KEY = 'x-choice-role-view'
INSTRUCTION = ('\nCONTEXT_ROLE_VIEW_1仅移出程序审计字段，完整档案另存。'
    '分析material_results.need_id对应material_needs的同local_id完整动作；未能精确对应时仍给actual_need。'
    '作者boundary.qualifier_ids对应writer_catalog.qualifiers的完整原限定；'
    '原文/反证/数字和局部边界仍须使用实际提供的目录，不得因审计字段移出扩展权限。')
LEGACY_CHOICE_INSTRUCTION = INSTRUCTION + (
    '\nCONTEXT_CHOICE_ROLE_VIEW_1在原角色视图上，由choice_catalog提供本次有限选择及完整组。'
    '旧finding_construction和fact_catalog的完整派生审计细表留档，未作为第二份模型目录重复发送；'
    '原requirements仍给出范围、描述和上限，source_slices/quote_units/text_directory仍给出实际精确来源。'
    '按choice_catalog选择本次ID，保留缺失/UNKNOWN、反证作用和逐卡处置；目录不是证据采用或补查许可。')
CHOICE_INSTRUCTION = LEGACY_CHOICE_INSTRUCTION.replace(LEGACY_CHOICE_VERSION, CHOICE_VERSION) + (
    '\n事实面range_coverage区分COMPLETE/PARTIAL/MISSING/UNKNOWN；complete_group_choice_ids给出完整来源组合，'
    'complete_source_choice_ids是单条即可覆盖本事实面完整范围的来源，partial_source_choice_ids只覆盖局部。'
    '引文unit_integrity=COMPLETE仅表示引文单元自身完整，不能据此声称事实面完整；物理范围完整也不证明语义支持。'
    '局部来源仍可作有明确限定的选择，不会自动替换为完整组合；非本事实面的来源不能因页相同而套用。'
    '目录绑定与重复审计哈希留档，本次catalog_sha256使用输出schema给定常量，不计算工作视图哈希。')
LEGACY_SHARED_CHOICE_INSTRUCTION = CHOICE_INSTRUCTION.replace(CHOICE_VERSION, LEGACY_SHARED_CHOICE_VERSION) + (
    '\nchoice_catalog各可用来源/登记计算的fact_choice_id给出本次事实符号，source_facts逐符号显式定义，'
    'FACT只引用已明确定义的符号。事实定义不自动选择支持关系或本问采用。'
    '完整shared_fact_catalog及物理身份留档，不重复展示；fact_catalog_sha256使用输出schema给定常量。'
    '事实符号不是另一份原文或新的取材许可。')
SHARED_CHOICE_INSTRUCTION = LEGACY_SHARED_CHOICE_INSTRUCTION.replace(LEGACY_SHARED_CHOICE_VERSION, SHARED_CHOICE_VERSION) + (
    '\nmanifest的record_delivery、text_ranges、source_slice_ranges仅在与完整projection逐值一致后移出；'
    '实际交付状态仍见records，精确原文/来源范围仍见text_directory和source_slices。'
    'manifest保留允许引用ID、锚定资格及原authority/state，移出重复清单不扩大采用权限。')


def _require(value, message):
    if not value:
        raise ValueError('Role view: ' + message)


def _analysis(projection):
    if 'canonical_coverage' in projection:
        canonical = projection['canonical_coverage']
        expected = [dict(c, state='ACQUIRED_NOT_DELIVERED') if c.get('state') == 'DELIVERED'
                    else c for c in canonical]
        _require(expected == projection.get('coverage'), 'coverage copies disagree')
        projection.pop('canonical_coverage')
    if 'projection_policy' in projection:
        _require(projection['projection_policy']['rules'] == projection['rules'], 'projection rules disagree')
        projection.pop('projection_policy')
    needs = {n['local_id']: n for n in projection.get('material_needs', [])}
    _require(len(needs) == len(projection.get('material_needs', [])), 'material need IDs collide')
    for result in projection.get('material_results', []):
        result.pop('content_sha256', None)  # Original content/provenance stays archived.
        actual = result.get('actual_need')
        if isinstance(actual, dict) and needs.get(actual.get('local_id')) == actual:
            _require('need_id' not in result, 'ambiguous material result need reference')
            result['need_id'] = actual['local_id']
            result.pop('actual_need')


def _choice_analysis(projection, version):
    """Detach superseded catalogs only after matching their original binding.

    C3 derives the finite directory from both full catalogs before this view is
    built. C4 reconstructs the same full projection, not this presentation.
    Physical requirements, all delivered text/cards and choices stay visible.
    """
    from finresearch.contracts.context_choices import ChoiceCatalog
    catalog = ChoiceCatalog.model_validate(projection.get('choice_catalog'))
    for field, digest in [('finding_construction', catalog.binding.construction_sha256),
                          ('fact_catalog', catalog.binding.fact_catalog_sha256)]:
        _require(field in projection and stable_sha256(projection[field]) == digest,
                 'choice audit catalog differs from original directory binding')
    _require(projection.get('company_id') == catalog.company_id,
             'choice view company differs from directory')
    # No shortened copy replaces source semantics. These original components
    # remain present alongside the explicit finite choices and all old cards.
    _require(all(field in projection for field in ('requirements', 'records', 'history_records',
        'source_slices', 'quote_units', 'text_directory', 'historical_text_directory')),
        'choice view is missing original source/requirement components')
    projection.pop('finding_construction')
    projection.pop('fact_catalog')
    if version in {SHARED_CHOICE_VERSION, LEGACY_SHARED_CHOICE_VERSION}:
        from finresearch.contracts.context_shared_choices import SharedFactCatalog
        facts = SharedFactCatalog.model_validate(projection.get('shared_fact_catalog'))
        _require(facts.canonical_catalog_sha256 == catalog.digest, 'shared fact directory differs from choices')
        for symbol, fact in facts.choices.items():
            directory = projection['choice_catalog']['calculations' if fact.kind == 'NUMBER' else 'sources']
            for choice in fact.alias_choice_ids:
                _require(choice in directory and 'fact_choice_id' not in directory[choice],
                         'shared symbol has an unknown or multiply owned choice')
                directory[choice]['fact_choice_id'] = symbol
        projection.pop('shared_fact_catalog')
    if version == LEGACY_CHOICE_VERSION:
        return
    _require(catalog.contract_revision in {'context-choice-catalog-3', 'context-choice-catalog-4'}, 'new workset needs exact facet coverage')
    directory = projection['choice_catalog']
    directory.pop('binding')
    for source in directory['sources'].values():
        source.pop('source_ranges_sha256')  # Exact origins remain in the original source directory.
    for group in directory['source_groups'].values():
        group.pop('reference_ranges_sha256')
        group.pop('combination_id')  # Model chooses group ID; original C2 identity remains archived.
    for item in directory['items'].values():
        for facet in item['facets'].values():
            # The exact disjoint partition replaces this duplicate list.
            coverage = facet['range_coverage']
            _require(set(facet['source_choice_ids']) == set(coverage['complete_source_choice_ids']) |
                     set(coverage['partial_source_choice_ids']), 'source coverage partition changed')
            facet.pop('source_choice_ids')
    for quote in projection['quote_units'].values():
        _require('unit_integrity' not in quote, 'ambiguous quote integrity label')
        quote['unit_integrity'] = quote.pop('completeness')


def _attribution(value):
    if isinstance(value, dict) and isinstance(value.get('attribution'), dict):
        value['attribution'].pop('source_scope_sha256', None)


def _writer(projection):
    catalog = projection.get('writer_catalog', {})
    qualifiers = catalog.get('qualifiers', {})
    for boundary in catalog.get('boundaries', {}).values():
        if 'original_requirements' not in boundary:
            continue
        originals = boundary['original_requirements']
        ids = [q['qualifier_id'] for q in originals]
        _require(len(ids) == len(set(ids)) and set(ids) == set(boundary['qualifier_ids']),
                 'boundary qualifier IDs disagree')
        for original in originals:
            current = qualifiers.get(original['qualifier_id'])
            _require(isinstance(current, dict) and all(current.get(k) == v for k, v in original.items()),
                     'boundary and qualifier meanings disagree')
        boundary.pop('original_requirements')
    for claim in catalog.get('statements', {}).values():
        claim.pop('basis_refs', None)  # Writer selects claim handles, not graph dependencies.
        _attribution(claim)
        for slot in claim.get('number_slots', []):
            _attribution(slot)
    for unit in projection.get('writing_units', []):
        unit.pop('accepted_commit_id', None)
        for boundary in unit.get('finding_boundaries', []):
            _attribution(boundary)


def _manifest_duplicates(projection):
    """Derive only the original projection's three duplicated audit lists."""
    return {
        'record_delivery': [dict(ref=r['ref'], lifecycle=r['lifecycle'],
            text_delivery=[loc['delivery'] for loc in r['payload']['locators']]
                if r['payload']['kind'] == 'EVIDENCE' else 'CARD_CONTENT_OR_EXACT_QUOTE_REFERENCE')
            for r in projection['records']],
        'text_ranges': [dict(text_id=key, **{k: v for k, v in value.items() if k != 'text'})
            for key, value in sorted(projection['text_directory'].items())],
        'source_slice_ranges': {key: value['origin'] for key, value in projection['source_slices'].items()},
    }


def focus_user(user, role, *, version=VERSION):
    """Return a fresh message view; never alter its full canonical input."""
    _require(role in {'ANALYSIS', 'WRITER'}, 'unsupported role')
    _require(version == VERSION or version in {CHOICE_VERSION, LEGACY_CHOICE_VERSION, SHARED_CHOICE_VERSION, LEGACY_SHARED_CHOICE_VERSION} and role == 'ANALYSIS',
             'unsupported role view version')
    _require(isinstance(user, dict) and 'role_view' not in user and isinstance(user.get('projection'), dict),
             'a full canonical user is required, not an already focused view')
    result = copy.deepcopy(user)
    if version == SHARED_CHOICE_VERSION:
        for field, value in _manifest_duplicates(user['projection']).items():
            _require(result.get('manifest', {}).get(field) == value, 'manifest duplicate differs from projection')
            result['manifest'].pop(field)
    (_analysis if role == 'ANALYSIS' else _writer)(result['projection'])
    if version in {CHOICE_VERSION, LEGACY_CHOICE_VERSION, SHARED_CHOICE_VERSION, LEGACY_SHARED_CHOICE_VERSION}:
        _choice_analysis(result['projection'], version)
    result['role_view'] = {'version': version, 'role': role, 'archive_user_sha256': stable_sha256(user)}
    return result


def restore_user(view, archived_projection):
    """Restore from original audit projection and verify the actual focused view.

    This is not a fallback for absent authority. A changed retained field is
    rejected even though a complete canonical projection exists on disk.
    """
    _require(isinstance(view, dict) and isinstance(view.get('role_view'), dict), 'focused view required')
    metadata = view['role_view']
    _require(set(metadata) == {'version', 'role', 'archive_user_sha256'} and metadata['version'] in {VERSION, CHOICE_VERSION, LEGACY_CHOICE_VERSION, SHARED_CHOICE_VERSION, LEGACY_SHARED_CHOICE_VERSION},
             'unknown version or metadata')
    result = copy.deepcopy(view)
    result.pop('role_view')
    result['projection'] = copy.deepcopy(archived_projection)
    if metadata['version'] == SHARED_CHOICE_VERSION:
        _require(metadata['role'] == 'ANALYSIS', 'compact shared view requires analysis role')
        for field, value in _manifest_duplicates(archived_projection).items():
            _require(field not in result['manifest'], 'compact manifest contains a detached duplicate')
            result['manifest'][field] = value
    _require(stable_sha256(result) == metadata['archive_user_sha256'], 'original user identity differs')
    _require(focus_user(result, metadata['role'], version=metadata['version']) == view, 'actual role view changed')
    return result


def compact_role_messages(messages, role, message_format):
    """Choose a complete, measured representation; no-gain inputs never grow.

    Callers restore an earlier focused C5 user before rebinding C6 identity.
    The actual schema remains explicit and byte-identical in all candidates.
    """
    from finresearch.workflow.projection.role_context import compact_messages, unpack_user, INSTRUCTION as SHARED_INSTRUCTION
    _require(role in {'PLANNER', 'ANALYSIS', 'WRITER'}, 'unsupported message role')
    _require(len(messages) == 2 and [m['role'] for m in messages] == ['system', 'user'],
             'one system and one user message required')
    user = unpack_user(json.loads(messages[1]['content']))
    _require('role_view' not in user, 'restore the original user before rebinding')
    inline = copy.deepcopy(messages)
    inline[0]['content'] = inline[0]['content'].replace(SHARED_CHOICE_INSTRUCTION, '').replace(LEGACY_SHARED_CHOICE_INSTRUCTION, '').replace(CHOICE_INSTRUCTION, '').replace(LEGACY_CHOICE_INSTRUCTION, '').replace(SHARED_INSTRUCTION, '').replace(INSTRUCTION, '')
    inline[1]['content'] = encoded(user)
    if role == 'PLANNER':
        # Planner uses its own existing schema delimiter. Compact its user JSON
        # only; do not invent a new planner wrapper or alter that schema.
        return min((messages, inline), key=lambda value: len(encoded(value).encode('utf-8')))
    focused = copy.deepcopy(inline)
    system = focused[0]['content']
    marker = next((m for m in ('\n输出schema：', '\n严格JSON schema：') if m in system), None)
    _require(marker is not None, 'explicit output schema required')
    prefix, schema = system.rsplit(marker, 1)
    contract = json.loads(schema)
    share_text = WRITER_TEXT_SCHEMA_KEY in contract
    if share_text:
        _require(role == 'WRITER' and contract[WRITER_TEXT_SCHEMA_KEY] is True,
                 'text sharing requires its explicit writer binding')
    baseline = compact_messages(inline, message_format, share_text=share_text)
    requested = contract.get(CHOICE_SCHEMA_KEY)
    _require(requested in {None, CHOICE_VERSION, LEGACY_CHOICE_VERSION, SHARED_CHOICE_VERSION, LEGACY_SHARED_CHOICE_VERSION}, 'unknown explicit choice role view')
    if requested is not None:
        from finresearch.contracts.context_choices import WIRE
        from finresearch.contracts.context_shared_choices import WIRE as SHARED_WIRE
        _require(role == 'ANALYSIS' and contract.get('x-analysis-choice-ingress') == (
            SHARED_WIRE if requested in {SHARED_CHOICE_VERSION, LEGACY_SHARED_CHOICE_VERSION} else WIRE),
                 'choice view requires its explicit analysis ingress')
    version = requested or VERSION
    instruction = (SHARED_CHOICE_INSTRUCTION if requested == SHARED_CHOICE_VERSION else
                   LEGACY_SHARED_CHOICE_INSTRUCTION if requested == LEGACY_SHARED_CHOICE_VERSION else
                   CHOICE_INSTRUCTION if requested == CHOICE_VERSION else
                   LEGACY_CHOICE_INSTRUCTION if requested else INSTRUCTION)
    focused[0]['content'] = prefix + instruction + marker + schema
    focused[1]['content'] = encoded(focus_user(user, role, version=version))
    focused = compact_messages(focused, message_format, share_text=share_text)
    return min((messages, baseline, focused), key=lambda value: len(encoded(value).encode('utf-8')))
