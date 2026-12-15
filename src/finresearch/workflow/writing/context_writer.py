"""C6 offline writer interpreter over a revalidated C5 handoff.

The q1 WriterPacket is an internal checking/rendering view, not the delivered
model context and not a q2 research execution fallback. C5 remains immutable.
"""
import copy
from dataclasses import dataclass
import json
import re

from finresearch.contracts.context_author import AuthorHandoff
from finresearch.contracts.metrics import stable_sha256
from finresearch.contracts.quality_v1 import WriterPacketQuality
from finresearch.storage.research_store_v2 import encoded
from finresearch.storage.session_store import UnsafeResume
from finresearch.workflow.projection.analysis_packets import measure_messages
from finresearch.workflow.writing.context_author import project
from finresearch.workflow.writing.final_packets import PreparedArticle
from finresearch.workflow.writing.quality_native_writer import decode_catalog

ADAPTER = 'context-writer-1-offline'
PIPELINE_SCOPE = 'CONTEXT_PIPELINE_OFFLINE'


def checked_artifact(artifact):
    h = AuthorHandoff.model_validate(artifact['handoff'])
    from finresearch.contracts.analysis_v2 import ContextLimits
    from finresearch.workflow.orchestration.input_check_scope import input_check_scope
    from finresearch.workflow.projection.context_role_view import WRITER_TEXT_SCHEMA_KEY
    frozen = artifact['projection']
    limits = ContextLimits.model_validate(frozen['limits'])
    message_format = frozen.get('message_format')
    share_text = frozen['schema'].get(WRITER_TEXT_SCHEMA_KEY) is True
    # Cache just the derived view. Compare the actual frozen payload and its
    # bindings every time, even when another consumer already rebuilt it.
    scope = input_check_scope()
    if scope is not None:
        key = stable_sha256([h.model_dump(mode='json'), artifact['archive'],
                             limits.model_dump(mode='json'), message_format, share_text])
    if scope is not None and scope.writer_projection and scope.writer_projection[0] == key:
        rebuilt = scope.writer_projection[1]
    else:
        rebuilt = project(h, artifact['archive'], limits, message_format=message_format, share_writer_text=share_text)
        if scope is not None:
            scope.writer_projection = key, copy.deepcopy(rebuilt)
    if (rebuilt != artifact['projection'] or rebuilt['status'] != 'READY'
            or h.input_revision != artifact['archive']['stop']['research_revision']
            or h.spec_sha256 != stable_sha256(artifact['archive']['spec'])
            or h.stop_sha256 != stable_sha256(artifact['archive']['stop'])
            or h.protocol_sha256 != stable_sha256(artifact['archive']['protocol'])
            or h.accepted_commits_sha256 != stable_sha256(artifact['archive']['commits'])):
        raise UnsafeResume('C6交接、独立义务或实际投影不匹配/不可完成')
    return h


def writer_view(artifact, work_id, contexts, stage_id, *, execution_scope=None):
    """Deterministic compatibility view of the *selected* accepted closure."""
    h = checked_artifact(artifact)
    archive = artifact['archive']
    quotes, sections, counts = {}, {}, {}
    from finresearch.contracts.leaf_analysis import LOCAL_REFINEMENT
    cross_item_companies = set()
    isolate_local_content = bool(contexts) and execution_scope == PIPELINE_SCOPE
    for company, context in contexts.items():
        p = context['canonical_packet']
        focus = (p.get('planning_leaf_workset') or {}).get('node_scope') or {}
        ingress = context.get('analysis_ingress') or {}
        isolate_local_content &= ingress.get('schema') == LOCAL_REFINEMENT and bool(ingress.get('company_roots'))
        if focus.get('other_item_roots'):
            cross_item_companies.add(company)
        for q in p['quote_units']:
            if q['quote_id'] in h.source_directory and h.source_directory[q['quote_id']]['kind'] == 'QUOTE':
                if q['quote_id'] in quotes and quotes[q['quote_id']] != q:
                    raise ValueError('C6引用身份冲突')
                quotes[q['quote_id']] = q
        for s in p['source_sections']:
            sections[stable_sha256(s)] = s
        for key, value in p['page_line_counts'].items():
            if key in counts and counts[key] != value:
                raise ValueError('C6页行范围冲突')
            counts[key] = value
    for entry in h.preflight.get('adopted_note_quotes', ()):
        from finresearch.workflow.evidence.evidence_units import verify_unit
        from finresearch.contracts.quality_v1 import QuoteUnit, RecordVersionQuality, SourceSection
        q = QuoteUnit.model_validate(entry['quote'])
        verify_unit(q, [RecordVersionQuality.model_validate(r) for r in archive['records']],
            sections=[SourceSection.model_validate(s) for s in sections.values()], page_line_counts=counts)
        quotes[q.quote_id] = q.model_dump(mode='json')
    if set(quotes) != {i for i, s in h.source_directory.items() if s['kind'] == 'QUOTE'}:
        raise ValueError('C6完整引用未交付')
    from finresearch.contracts.quality_v1 import NumberSlotQuality
    slots = {s['number_slot_id']: {k: v for k, v in s.items() if k in NumberSlotQuality.model_fields}
        for c in h.catalog['statements'].values() for s in c['number_slots']}
    outlines = []
    for u in h.writing_units:
        outlines.append({'company_id': u.company_id, 'item_id': u.item_id, 'status': u.status,
            'finding_refs': [r.model_dump(mode='json') for r in u.finding_refs],
            'quote_ids': [i for i in u.evidence_ids if i in quotes], 'qualifier_ids': list(u.qualifier_ids),
            'number_refs': list({stable_sha256(s['record_ref']): s['record_ref']
                for handle in u.claim_handles for s in h.catalog['statements'][handle]['number_slots']}.values())})
    qualifiers = [{k: v for k, v in q.items() if k != 'local_only'} for q in h.catalog['qualifiers'].values()]
    from finresearch.workflow.writing.context_author_amounts import writer_amounts
    amounts = writer_amounts(contexts, archive['commits'], h.catalog)
    # A finding may be reused by two questions with different adopted source windows.
    scoped_ranges = {}
    for claim in h.catalog['statements'].values():
        if claim['company_id'] in cross_item_companies:
            origins = [part['origin'] for source in claim['evidence_ids']
                       for part in h.source_directory[source].get('range_parts', ())]
            if origins:
                scoped_ranges[stable_sha256([claim['item_id'], claim['claim_ref']])] = list(
                    {stable_sha256(origin): origin for origin in origins}.values())
    stop = archive['stop']
    return WriterPacketQuality(spec=archive['spec'], work_item_id=work_id,
        accepted_commit_ids=[c['result']['operation_id'] for c in archive['commits'].values()],
        quote_units=list(quotes.values()), qualifiers=qualifiers, number_slots=list(slots.values()), input_revision=h.input_revision,
        final_revision=h.input_revision, effective_records=archive['records'], relations=archive['relations'],
        answer_outline=outlines, source_sections=list(sections.values()), page_line_counts=counts,
        source_lock_sha256=h.source_lock_sha256,
        context_policy={'adapter': ADAPTER, 'stage_id': stage_id, 'handoff_sha256': stable_sha256(artifact),
            **({'display_revision': 'adopted-ranges-display-1', 'citation_ranges': h.preflight['citation_ranges']}
               if h.preflight.get('citation_ranges') else {}),
            **({'item_citation_ranges': scoped_ranges} if scoped_ranges else {}),
            **({'derived_amounts': amounts} if amounts else {}),
            **({'execution_scope': execution_scope} if execution_scope is not None else {}),
            **({'isolate_local_content': True} if isolate_local_content else {}),
            'obligations_sha256': stable_sha256(h.obligations.model_dump(mode='json')),
            'authority': 'INTERNAL_CHECKING_VIEW_NOT_ACTUAL_MESSAGES_OR_NEW_RESEARCH'},
        planning_context=archive['planning_context'], research_answers=stop.get('research_answers', []),
        stop_reason=stop['handoff_stop_reason'], stop_detail=stop['stop_detail'])


def _project_table_context_limits(projection, frozen_limits):
    """Explain a frozen numeric-only exception without adding a citation choice."""
    from finresearch.contracts.leaf_analysis import TABLE_VALUES_ONLY

    units = {(u['company_id'], u['item_id']): u for u in projection['writing_units']}
    seen = set()
    for limit in frozen_limits:
        key = (limit['company_id'], limit['item_id'])
        facet_id = limit['facet_id']
        unit = units.get(key)
        identity = (*key, facet_id)
        if (unit is None or unit['status'] != 'LIMITED' or identity in seen
                or facet_id not in unit['incomplete']['missing_facets']
                or not any(f['facet_id'] == facet_id and f['scope_kind'] == 'TABLE_CONTEXT'
                           and f['adopted_status'] == 'MISSING' and not f['evidence_ids']
                           for f in unit['facet_requirements'])):
            raise UnsafeResume('作者表文限制与本问冻结的引用范围不一致')
        seen.add(identity)
        unit.setdefault('table_context_limits', []).append({
            'facet_id': facet_id, 'reason': TABLE_VALUES_ONLY,
            'wording': '所引原表数值已核对。整段表文未被此问采用，引用仍以冻结的数值来源范围为准。'})


def execution_messages(artifact, packet, stage_id):
    """Keep C5 payload/obligations; rebind the new C6 packet and stage identity."""
    checked_artifact(artifact)
    p = artifact['projection']
    schema = copy.deepcopy(p['schema'])
    packet_sha = stable_sha256(packet.model_dump(mode='json'))
    schema['properties']['final_packet_sha256']['const'] = packet_sha
    from finresearch.workflow.projection.role_context import unpack_user, compact_messages
    user = unpack_user(json.loads(p['messages'][1]['content']))
    from finresearch.workflow.projection.context_role_view import SCHEMA_KEY, VERSION, restore_user, compact_role_messages
    role_view = schema.get(SCHEMA_KEY)
    if role_view is not None and role_view != VERSION:
        raise ValueError('Unknown author role view version')
    if 'role_view' in user:
        if role_view is None:
            raise ValueError('Author role view requires its explicit schema binding')
        user = restore_user(user, p['payload'])
    show_table_limits = packet.context_policy.get('project_table_context_limits') is True
    if show_table_limits:
        _project_table_context_limits(user['projection'], packet.context_policy['table_context_limits'])
    user['binding']['final_packet_sha256'] = packet_sha
    scope = packet.context_policy.get('execution_scope', 'WRITER_STAGE_ONLY_NOT_FULL_RESEARCH')
    if scope not in {'WRITER_STAGE_ONLY_NOT_FULL_RESEARCH', PIPELINE_SCOPE}:
        raise ValueError('Unknown context writer execution scope')
    user['stage_binding'] = {'adapter': ADAPTER, 'stage_id': stage_id,
        'c5_artifact_sha256': stable_sha256(artifact), 'scope': scope}
    system = p['messages'][0]['content'].rsplit('\n严格JSON schema：', 1)[0]
    system += ('\n新流程离线作者：仅组织本任务已接受的C5成果；整链工程成功不代表独立内容通过。'
               if scope == PIPELINE_SCOPE else
               '\nC6离线作者专项：仅执行本次冻结成文任务；不得将专项成功写成整链或独立内容通过。')
    if show_table_limits:
        system += ('\nwriting_units 中的 table_context_limits 说明本问原表数值和整段表文的不同引用范围。'
                   '在本问成文保留此限制，也保留自由分析数字待核的原限定。')
    messages = [{'role': 'system', 'content': system + '\n严格JSON schema：' + encoded(schema)},
        {'role': 'user', 'content': encoded(user)}]
    messages = (compact_role_messages(messages, 'WRITER', p.get('message_format')) if role_view
                else compact_messages(messages, p.get('message_format')))
    from finresearch.contracts.analysis_v2 import ContextLimits
    measurement = measure_messages(messages, ContextLimits.model_validate(p['limits']))
    if not measurement['fits']:
        raise ValueError('C6实际包装超长，禁止截断或发送')
    return messages, schema, measurement


@dataclass(frozen=True)
class PreparedContextArticle(PreparedArticle):
    context_artifact: dict


def _check_prepared(prepared):
    if type(prepared) is not PreparedContextArticle:
        raise ValueError('C6须使用显式冻结作者适配器')
    h = checked_artifact(prepared.context_artifact)
    policy = prepared.packet.context_policy
    if (policy.get('adapter') != ADAPTER or policy.get('handoff_sha256') != stable_sha256(prepared.context_artifact)
            or policy.get('obligations_sha256') != stable_sha256(h.obligations.model_dump(mode='json'))):
        raise UnsafeResume('C6核验视图没有绑定原交接与义务')
    messages, schema, measured = execution_messages(prepared.context_artifact, prepared.packet, policy['stage_id'])
    if (messages != prepared.messages or measured != prepared.measurement
            or stable_sha256(messages) != prepared.identity.prompt_sha256
            or stable_sha256(schema) != prepared.identity.schema_sha256
            or stable_sha256(prepared.packet.model_dump(mode='json')) != prepared.identity.packet_sha256):
        raise UnsafeResume('C6实际消息、schema或核验视图变化')
    return h


def decode(prepared, raw_text):
    h = _check_prepared(prepared)
    choices = _writer_catalog(h)
    if not prepared.packet.context_policy.get('isolate_local_content'):
        return decode_catalog(prepared.packet, json.loads(raw_text), choices)
    return _decode_candidate(prepared, raw_text, choices)


def _known_reference(known, kind, key):
    if kind == 'boundary':
        return all(handle in known[kind] for handle in key.split(','))
    if kind == 'number':
        key = key.rsplit(':', 1)[0]
    return key in known[kind]


def _unsupported_comparison(text, tokens, choices, coverage):
    """Isolate an explicit peer ranking when the cited question has no peer evidence."""
    if not coverage:
        return False
    items = {choices['statements'][key]['item_id'] for kind, key in tokens if kind == 'claim'}
    gaps = [s for s in coverage if s['without_evidence'] and (not items or s['item_id'] in items)]
    if not gaps:
        return False
    for phrase in re.split(r'[。！？；，\n]', text):
        if re.search(r'(?:无法|难以|不能|不足以|不宜|没有依据|未能|不代表|无法断言|尚不清楚|不能据此)[^。]{0,16}'
                     r'(?:判断|比较|推断|认定|说明|确认|跑赢|超过|领先|高于|低于)', phrase):
            continue
        if not any(len(s['with_evidence']) < 2 or any(c in phrase for c in s['without_evidence']) for s in gaps):
            continue
        if re.search(r'跑赢|跑输|胜过|落后于|领先于|居首|排名第|明显领先|表现更[好差]|优于同行', phrase):
            return True
        target = re.search(r'(?:高于|低于|超过|优于|不及|逊于|强于|弱于|比(?=.{1,15}更[高低好差]))\s*(.+)', phrase)
        if target and not re.match(r'(?:上年|去年|同期|上期|上季|本期|历史|预期|预算|前期|此前|过去|'
                                   r'[\d一二三四五六七八九十百千万亿两零负约近+-])', target[1]):
            return True
    return False


def _decode_candidate(prepared, raw_text, choices):
    from pydantic import TypeAdapter
    from finresearch.contracts.research_v2 import Identifier
    from finresearch.workflow.analysis.context_analysis import _strict_json
    from finresearch.workflow.writing.context_writer_candidates import _header_errors
    from finresearch.workflow.writing.quality_final import ORGANIZATIONAL_HEADINGS
    from finresearch.workflow.writing.quality_native_writer import TOKEN

    data = _strict_json(raw_text)
    if errors := _header_errors(data, prepared):
        raise ValueError(errors[0])

    paragraphs, ids = data['paragraphs'], set()
    check_id = TypeAdapter(Identifier)
    headings = set(ORGANIZATIONAL_HEADINGS) | {i.question for i in prepared.packet.spec.answer_items}
    omitted_headings = {}
    for paragraph in paragraphs:
        if not isinstance(paragraph, dict) or not {'paragraph_id', 'text'} <= paragraph.keys():
            raise ValueError('作者自然段结构缺失')
        if not paragraph.keys() <= {'paragraph_id', 'text', 'optional_heading', 'boundary_scope'}:
            raise ValueError('自然段含未知/派生字段')
        identifier = check_id.validate_python(paragraph['paragraph_id'], strict=True)
        text = paragraph['text']
        heading = paragraph.get('optional_heading')
        if (identifier in ids or not isinstance(text, str) or len(text.strip()) < 2
                or '\r' in text or '\n' in text
                or paragraph.get('boundary_scope', 'PARAGRAPH') not in ('PARAGRAPH', 'DOCUMENT')
                or heading is not None and not isinstance(heading, str)):
            raise ValueError('作者自然段身份、文字或范围无效')
        if heading is not None and heading not in headings:
            # A free-form heading may itself assert an unsupported fact. Omit
            # it without changing the receipt or exempting the body from review.
            omitted_headings[identifier] = stable_sha256(heading)
        ids.add(identifier)

    issues = {}
    known = {'claim': choices['statements'], 'boundary': choices['boundaries'], 'quote': choices['quotes'],
             'fact': choices.get('facts', {}), 'number': {s['number_slot_id']
             for c in choices['statements'].values() for s in c['number_slots']}}
    for p in paragraphs:
        marker = TOKEN.fullmatch(p['text'])
        tokens = TOKEN.findall(p['text'])
        if (marker and marker[1] == 'quote' and marker[2] not in choices['quotes']
                and p.get('boundary_scope', 'PARAGRAPH') == 'PARAGRAPH'):
            issues[p['paragraph_id']] = 'QUOTE_NOT_IN_FROZEN_CATALOG'
        elif any(not _known_reference(known, kind, key) for kind, key in tokens):
            issues[p['paragraph_id']] = 'REFERENCE_NOT_IN_FROZEN_CATALOG'
        elif _unsupported_comparison(TOKEN.sub(lambda m: '0' if m[1] == 'number' else '', p['text']), tokens, choices,
                                     prepared.packet.stop_detail.get('sample_coverage')):
            issues[p['paragraph_id']] = 'INSUFFICIENT_COMPANY_COVERAGE'

    def selected():
        return dict(data, paragraphs=[
            dict(p, optional_heading=None) if p['paragraph_id'] in omitted_headings else p
            for p in paragraphs if p['paragraph_id'] not in issues])

    draft, projection = decode_catalog(prepared.packet, selected(), choices, carry_document_limits=True)
    local_content = {}
    verdict = _validate(prepared, draft, complete=True, local_content=local_content)
    if not verdict['accepted']:
        if set(verdict['errors']) - {error for errors in local_content.values() for error in errors} or not local_content:
            if issues:
                raise ValueError('隔离无效引文后正文未通过完整校验')
            return draft, projection
        original, original_projection = draft, projection
        bound_quote_removed = bool(issues)
        issues.update((identifier, 'UNSUPPORTED_FINANCIAL_ASSERTION') for identifier in local_content)
        try:
            draft, projection = decode_catalog(prepared.packet, selected(), choices, carry_document_limits=True)
        except ValueError:
            if bound_quote_removed:
                raise
            return original, original_projection
        if not _validate(prepared, draft, complete=True)['accepted']:
            if bound_quote_removed:
                raise ValueError('隔离后原稿缺失必要内容')
            return original, original_projection
    if issues:
        projection = (*projection, {'kind': 'WRITER_PARAGRAPHS_ISOLATED',
            'original_payload_sha256': stable_sha256(data),
            'paragraphs': [{'paragraph_id': p['paragraph_id'], 'sha256': stable_sha256(p),
                            'reason': issues[p['paragraph_id']]} for p in paragraphs if p['paragraph_id'] in issues]})
    if omitted_headings:
        projection = (*projection, *({'kind': 'WRITER_HEADING_OMITTED', 'paragraph_id': key, 'sha256': digest}
                                     for key, digest in omitted_headings.items() if key not in issues))
    return draft, projection


def _writer_catalog(h):
    """The original C5 choices, including its exact complete-quote mapping."""
    choices = copy.deepcopy(h.catalog)
    choices['quotes'] = {}
    for handle, q in h.catalog['quotes'].items():
        keys = [k.split(':', 1) for k in q['item_keys']]
        companies = {k[0] for k in keys}
        if len(companies) != 1:
            raise ValueError('C6完整引用串公司')
        choices['quotes'][handle] = {'quote_id': q['evidence_id'], 'company_id': keys[0][0],
            'item_ids': [k[1] for k in keys]}
    return choices


def _financial_errors(handoff, archive, draft, *, local_content=None):
    """Candidate assertions use the same accepted C5 closure, never raw corpus.

    Reported-flow availability is per company/item; an aging condition belongs
    to the specific claim. Qualifiers use their actual applicability, too.
    """
    claims = {handle: claim for handle, claim in handoff.catalog['statements'].items()
              if 'attribution' in claim}
    if not claims:
        return []
    from finresearch.workflow.evidence.context_evidence import ref_key
    from finresearch.workflow.analysis.context_fulfillment import accepted_closure
    from finresearch.workflow.analysis.context_financial_assertions import disclosure_texts, source_financial_risks
    from finresearch.workflow.writing.quality_article_validation import known_risks
    records = {ref_key(r['ref']): r for r in archive['records'] if r['lifecycle'] == 'CURRENT'}
    relations = archive['relations']

    def payloads(refs):
        return [r['payload'] for r in accepted_closure(refs, records, relations).values()]

    own = {handle: disclosure_texts(payloads((claim['claim_ref'],))) for handle, claim in claims.items()}
    item_facts = {(u.company_id, u.item_id): payloads(u.finding_refs) for u in handoff.writing_units}
    by_ref = {(stable_sha256(c['claim_ref']), c['item_id']): handle for handle, c in claims.items()}
    errors = []
    for paragraph in draft.paragraphs:
        start = len(errors)
        for segment in paragraph.segments:
            if segment.kind == 'PROSE':
                for clause in segment.clauses:
                    for ref in clause.claim_refs:
                        for item in clause.item_ids:
                            handle = by_ref.get((stable_sha256(ref.model_dump(mode='json')), item))
                            if handle is None:
                                continue  # membership is checked by the existing validator
                            claim = claims[handle]
                            facts = item_facts[(claim['company_id'], claim['item_id'])]
                            span = segment.text[clause.start:clause.end]
                            root = records[ref_key(claim['claim_ref'])]['payload']
                            if (claim.get('number_policy') and root.get('phenomenon_type') == 'NUMERIC'
                                    and len(claim['period_scope']) == 1):
                                years = {int(y) for y in re.findall(r'(?<!\d)(20\d{2})(?!\d)', span)}
                                if not years <= set(claim['period_scope']) or re.search(r'同比|较上年|较去年|跨年|两年间', span):
                                    errors.append('单年数值命题不能由作者首次拼出跨期比较')
                            errors.extend(source_financial_risks(span,
                                own[handle], item_sources=disclosure_texts(facts)))
            elif segment.kind == 'AUTHORED_QUALIFIER':
                for boundary in handoff.catalog['boundaries'].values():
                    if not set(boundary['qualifier_ids']) <= set(segment.qualifier_ids):
                        continue
                    handles = set(boundary['applicable_claim_handles']) & claims.keys()
                    keys = {(claims[handle]['company_id'], claims[handle]['item_id']) for handle in handles}
                    keys.update(key for key in item_facts
                        if (not boundary['company_ids'] or key[0] in boundary['company_ids'])
                        and (not boundary['item_ids'] or key[1] in boundary['item_ids'])
                        and not boundary['applicable_claim_handles'])
                    sources = [source for handle in handles for source in own[handle]]
                    facts = [p for key in keys for p in item_facts[key]]
                    errors.extend(source_financial_risks(segment.text, sources,
                        item_sources=disclosure_texts(facts)))
                    for key in keys:
                        scoped = item_facts[key]
                        fields = {p['slot'] for p in scoped if p['kind'] == 'CALCULATION'}
                        periods = {tuple(p['calculation']['comparison_period']) for p in scoped
                            if p['kind'] == 'CALCULATION' and p['slot'] == 'revenue_ocf_growth_gap_pp'}
                        errors.extend(known_risks(segment.text, {'ATTRIBUTED_EXPLANATION'}, fields,
                            growth_gap_periods=periods))
        if local_content is not None and len(errors) > start:
            local_content.setdefault(paragraph.paragraph_id, []).extend(
                error for error in errors[start:] if error != '禁止交易建议或新增综合排名')
    return errors


def validate(prepared, draft):
    return _validate(prepared, draft, complete=True)


def validate_paragraph_view(prepared, draft):
    """Explicit scoped C6 check; the complete publication gate is unchanged."""
    result = _validate(prepared, draft, complete=False)
    result.update(full_response_accepted=False, execution_allowed=False,
        not_checked=['GLOBAL_REQUIRED_NUMBERS_AND_AMOUNTS', 'GLOBAL_NONCOMPARABLE_EXPLANATIONS',
            'GLOBAL_ITEM_COVERAGE', 'GLOBAL_REQUIRED_QUALIFIERS', 'PUBLICATION', 'SEMANTIC_CERTIFICATION'])
    return result


def _validate(prepared, draft, *, complete, local_content=None):
    """Same AuthorObligations drive prompt and actual local acceptance.

    A known-risk screen is not a semantic certifier. Full source/boundary
    comparisons are retained for independent review, including 032 known vs
    unknown distinctions. No generated financial text or repair is performed.
    """
    h = _check_prepared(prepared)
    from finresearch.workflow.writing.quality_article_validation import _validate as validate_existing
    # This adapter already revalidated the immutable C5 artifact above. Its
    # exact claim/item applicability is also what the writer actually received.
    # The legacy packet view drops local_only and must not re-infer a broader
    # scope from a finding reused in several items. All membership, presence,
    # document/local placement and complete-coverage gates remain in force.
    scoped_qualifiers = {(stable_sha256(c['claim_ref']), c['item_id'], c['company_id']):
        set(c['qualifier_ids']) for c in h.catalog['statements'].values()}
    def qualifier_requirements(refs, item_ids, company):
        return set().union(*(scoped_qualifiers.get(
            (stable_sha256(ref.model_dump(mode='json')), item, company), set())
            for ref in refs for item in item_ids))
    result = validate_existing(prepared, draft, complete=complete,
        qualifier_requirements=qualifier_requirements, local_content=local_content)
    if not complete:
        result['scope_accepted'] = result.pop('accepted')
    errors = result['errors']
    errors.extend(_financial_errors(h, prepared.context_artifact['archive'], draft, local_content=local_content))
    # Re-decode the exact raw receipt and require equality at publication, too.
    by_claim = {(stable_sha256(c['claim_ref']), c['item_id']): (handle, c)
        for handle, c in h.catalog['statements'].items()}
    seen_numbers, content_items, boundary_uses = [], set(), []
    claim_texts = {}
    def displayed(handle, slot, obligation):
        if slot not in obligation.number_slot_ids:
            return False
        if handle in obligation.allowed_claim_handles:
            return True
        # Two questions may adopt the exact same registered calculation. Require
        # both conclusions in the text, but print that number only once.
        source = h.catalog['statements'][handle]
        return any(other in claim_texts and source['company_id'] == obligation.company_id
                   and source['claim_ref'] == h.catalog['statements'][other]['claim_ref']
                   for other in obligation.allowed_claim_handles)
    document_handles = set()
    for paragraph in draft.paragraphs:
        for s in paragraph.segments:
            if s.kind == 'AUTHORED_QUALIFIER' and s.scope == 'DOCUMENT':
                document_handles.update(handle for handle, b in h.catalog['boundaries'].items()
                    if set(b['qualifier_ids']) <= set(s.qualifier_ids) and b['allow_document_scope'])
    for paragraph in draft.paragraphs:
        local = set()
        for s in paragraph.segments:
            if s.kind == 'AUTHORED_QUALIFIER':
                handles = {handle for handle, b in h.catalog['boundaries'].items()
                    if set(b['qualifier_ids']) <= set(s.qualifier_ids)}
                if s.scope == 'PARAGRAPH':
                    local.update(handles)
                boundary_uses.append({'paragraph_id': paragraph.paragraph_id, 'text': s.text,
                    'handles': sorted(handles), 'scope': s.scope})
        for s in paragraph.segments:
            refs = ([(r, item) for c in s.clauses for r in c.claim_refs for item in c.item_ids]
                if s.kind == 'PROSE' else [(r, item) for r in s.claim_refs for item in s.item_ids]
                if s.kind == 'NUMBER' else [])
            for ref, item in refs:
                pair = by_claim.get((stable_sha256(ref.model_dump(mode='json')), item))
                if pair is None:
                    errors.append('C6正文命题不在已交付目录'); continue
                handle, claim = pair
                if s.kind == 'PROSE':
                    claim_texts.setdefault(handle, []).extend(s.text[c.start:c.end] for c in s.clauses
                        if ref in c.claim_refs and item in c.item_ids)
                content_items.add(claim['company_id'] + ':' + claim['item_id'])
                if not set(claim['required_boundary_handles']) <= local | document_handles:
                    errors.append('C6具体边界未在本段或合法共享范围表达')
                if s.kind == 'NUMBER':
                    if s.number_slot_id in prepared.packet.context_policy.get('derived_amounts', {}) and not any(
                            n['number_slot_id'] == s.number_slot_id for n in claim['number_slots']):
                        errors.append('C6附注金额槽不属于本命题，不能借同一EVIDENCE替换')
                    seen_numbers.append((handle, s.number_slot_id))
    obligation_checks = []
    amount_checks = []
    explanation_checks = []
    fact_checks = []
    quote_checks = []
    if complete:
        for fact_handle, obligation in h.catalog.get('required_quotes', {}).items():
            quote_ids = {h.catalog['quotes'][handle]['evidence_id'] for handle in obligation['quote_handles']}
            passed = obligation.get('disposition') == 'EXPLICIT_LIMITED' or any(s.kind == 'QUOTE' and s.quote_id in quote_ids and obligation['item_id'] in s.item_ids
                for p in draft.paragraphs for s in p.segments)
            quote_checks.append({'fact_handle': fact_handle, 'fact_id': obligation['fact_id'], 'satisfied': passed})
            if not passed:
                errors.append('C6必需附注引文未在对应问项展示：' + obligation['fact_id'])
        for fact_id, fact in h.catalog.get('facts', {}).items():
            passed = any(fact['text'] in ''.join(claim_texts.get(handle, ())) for handle in fact['allowed_claim_handles'])
            fact_checks.append({'fact_handle': fact_id, 'fact_id': fact['fact_id'], 'satisfied': passed})
            if not passed:
                errors.append('C6必需成文事实未在对应正文表达：' + fact['fact_id'])
        for o in getattr(h.obligations, 'derived_amounts', ()):
            passed = o.disposition == 'EXPLICIT_LIMITED' or (o.disposition == 'REACHABLE' and any(
                handle in o.allowed_claim_handles and slot in o.number_slot_ids for handle, slot in seen_numbers))
            amount_checks.append({'obligation_id': o.obligation_id, 'satisfied': passed, 'disposition': o.disposition})
            if not passed:
                errors.append('C6附注金额义务未在对应正文实际使用：' + o.obligation_id)
        explanations = getattr(h.obligations, 'explanations', ())
        if explanations:
            from finresearch.workflow.writing.context_author_explanations import expressed
            for explanation in explanations:
                actual_text = [s.text for p in draft.paragraphs for s in p.segments
                    if s.kind == 'AUTHORED_QUALIFIER' and explanation.qualifier_id in s.qualifier_ids]
                passed = any(expressed(explanation, text) for text in actual_text)
                explanation_checks.append({'obligation_id': explanation.obligation_id, 'satisfied': passed,
                    'calculation_ref': explanation.calculation_ref.model_dump(mode='json'),
                    'qualifier_id': explanation.qualifier_id})
                if not passed:
                    errors.append('C6不可比原因未在对应局部限定实际说明：' + explanation.obligation_id)
        explained = {c['obligation_id'] for c in explanation_checks if c['satisfied']}
        expressed_qualifiers = {qid for use in boundary_uses for handle in use['handles']
                                for qid in h.catalog['boundaries'][handle]['qualifier_ids']}
        for o in h.obligations.numbers:
            if o.disposition == 'ALLOWED_LIMITED':
                passed = set(o.limited_qualifier_ids) <= expressed_qualifiers
            elif o.disposition == 'EXPLICIT_NONCOMPARABLE' and hasattr(h.obligations, 'explanation_policy'):
                required = {e.obligation_id for e in explanations if e.company_id == o.company_id
                    and e.parent_requirement_id == o.parent_requirement_id
                    and (o.item_id is None or e.item_id == o.item_id) and e.calculation_ref in o.unusable_refs}
                passed = bool(required) and required <= explained
            else:
                passed = (o.disposition == 'EXPLICIT_NONCOMPARABLE' or any(
                    displayed(handle, slot, o) for handle, slot in seen_numbers))
            obligation_checks.append({'obligation_id': o.obligation_id, 'satisfied': passed,
                'disposition': o.disposition})
            if not passed:
                errors.append('C6独立数字义务未满足：' + o.obligation_id)
        # Limited/open items may use their real scoped boundary, answered items
        # need a substantive claim. QUOTE alone cannot replace accepted findings.
        for u in h.writing_units:
            key = u.company_id + ':' + u.item_id
            if key not in content_items and (u.status == 'ANSWERED' or not any(
                    set(u.qualifier_ids) & set(h.catalog['boundaries'][b]['qualifier_ids'])
                    for use in boundary_uses for b in use['handles'])):
                errors.append('C6必答问项缺实质内容或明确限定：' + key)
    result['errors'] = list(dict.fromkeys(errors))
    result['accepted' if complete else 'scope_accepted'] = not result['errors']
    result['context_author_validation'] = {'adapter': ADAPTER,
        'handoff_sha256': stable_sha256(prepared.context_artifact),
        'obligations_sha256': stable_sha256(h.obligations.model_dump(mode='json')),
        'number_checks': obligation_checks, 'boundary_uses': boundary_uses,
        **({'required_quote_checks': quote_checks} if h.catalog.get('required_quotes') else {}),
        **({'writer_fact_checks': fact_checks} if h.catalog.get('facts') else {}),
        **({'derived_amount_checks': amount_checks} if hasattr(h.obligations, 'derived_amounts') else {}),
        **({'explanation_checks': explanation_checks} if hasattr(h.obligations, 'explanation_policy') else {}),
        'semantic_certification': False}
    if complete:
        result['semantic_review_bundle']['writing_units'] = [u.model_dump(mode='json') for u in h.writing_units]
        result['semantic_review_bundle']['author_obligations'] = h.obligations.model_dump(mode='json')
        result['semantic_review_bundle']['delivered_sources'] = h.source_directory
    else:
        result['semantic_review_bundle']['frozen_handoff'] = {
            'artifact_sha256': stable_sha256(prepared.context_artifact),
            'obligations_sha256': stable_sha256(h.obligations.model_dump(mode='json')),
            'source_directory_sha256': stable_sha256(h.source_directory)}
    return result


def decode_prepared(prepared, raw_text):
    from finresearch.workflow.writing.context_writer_repair_ingress import PreparedWriterRepair, decode as decode_repair
    if type(prepared) is PreparedWriterRepair:
        return decode_repair(prepared, raw_text)
    if type(prepared) is PreparedContextArticle:
        return decode(prepared, raw_text)
    from finresearch.workflow.writing.quality_writer_selection import decode as decode_existing
    return decode_existing(prepared.packet, raw_text)
