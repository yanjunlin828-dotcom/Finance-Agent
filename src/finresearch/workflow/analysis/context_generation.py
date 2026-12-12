"""Versioned generation constraints, never evidence synthesis or action admission."""
import copy

from finresearch.contracts.context_quality_v2 import EvidenceRegistry, SourceSlice
from finresearch.contracts.metrics import stable_sha256
from finresearch.workflow.evidence.context_evidence import _cells, _registry, _required, _slice, _union, quote_ranges, ref_key
from finresearch.workflow.evidence.context_fact_catalog import VERSION as CATALOG_VERSION

GENERATION = 'CONTEXT_ANALYSIS_GENERATION_2'
FOLLOWUP = 'context-followup-1'
FINDINGS = ['PHENOMENON', 'JUDGMENT']
COUNTER_ROLES = ['WEAKEN', 'CONTRADICT', 'CONTEXT']


def _matches(company, item):
    return {'properties': {'company_id': {'const': company}, 'item_id': {'const': item}},
            'required': ['company_id', 'item_id']}


def _related(company, items, requirements=()):
    bindings = []
    if items:
        bindings.append({'properties': {'answer_item_ids': {'contains': {'enum': list(items)}}},
                         'required': ['answer_item_ids']})
    elif requirements:
        bindings.append({'properties': {'answer_requirement_ids': {'contains': {'enum': list(requirements)}}},
                         'required': ['answer_requirement_ids']})
    return {'allOf': [{'properties': {'company_id': {'const': company}}, 'required': ['company_id']},
                      {'anyOf': bindings} if bindings else {'not': {}}]}


def _needs(rule):
    return {'properties': {'proposal': {'properties': {'needs': {'contains': rule}}, 'required': ['needs']}},
            'required': ['proposal']}


def refine_schema(schema, packet, projection):
    schema = copy.deepcopy(schema)
    schema['x-generation-contract'] = GENERATION
    defs = schema['$defs']
    for name, field, array in [('AnswerItemEvaluation', 'finding_refs', True),
                               ('NeedEvaluationQuality', 'finding_refs', True),
                               ('FindingReview', 'finding_ref', False),
                               ('EvidenceUse', 'finding_ref', False),
                               ('FindingBoundary', 'finding_ref', False)]:
        prop = defs[name]['properties'][field]
        target = prop['items'] if array else prop
        narrowed = {'allOf': [copy.deepcopy(target),
                    {'properties': {'kind': {'enum': FINDINGS}}, 'required': ['kind']}]}
        if array:
            prop['items'] = narrowed
        else:
            defs[name]['properties'][field] = narrowed
    use = defs['EvidenceUse']
    use['properties']['facet_ids'].update(minItems=1, uniqueItems=True)
    for name in ('quote_ids', 'source_slice_ids'):
        use['properties'][name]['uniqueItems'] = True
    use['anyOf'] = [{'properties': {name: {'minItems': 1}}, 'required': [name]}
                    for name in ('quote_ids', 'source_slice_ids')]
    use['allOf'] = []
    evaluation = defs['AnswerItemEvaluation']
    evaluation['allOf'] = [
        {'if': {'properties': {'status': {'const': 'LIMITED'}}, 'required': ['status']},
         'then': {'properties': {'limitation_requirements': {'minItems': 1}},
                  'required': ['limitation_requirements']}},
        {'if': {'properties': {'status': {'const': 'ANSWERED'}}, 'required': ['status']},
         'then': {'properties': {'finding_refs': {'minItems': 1}, 'gap_refs': {'maxItems': 0}},
                  'required': ['finding_refs']}}]
    need_evaluation = defs['NeedEvaluationQuality']
    need_evaluation.setdefault('allOf', []).append({
        'if': {'not': {'properties': {'finding_refs': {'minItems': 1}}, 'required': ['finding_refs']}},
        'then': {'properties': {'not_used_reason': {'type': 'string', 'minLength': 1}},
                 'required': ['not_used_reason']}})
    schema.setdefault('allOf', [])
    candidates = []
    payload = projection['payload']
    activation = payload.get('activation')
    for req in payload['requirements']:
        company, item = req['company_id'], req['item_id']
        active = (activation['prepared_facets'] if activation is not None else
                  payload['projection_policy']['activated']).get(company + ':' + item, [])
        facets = [f for f in req['facets'] if f['mandatory'] or f['facet_id'] in active]
        allowed = [f['facet_id'] for f in facets]
        use['allOf'].append({'if': _matches(company, item), 'then': {'properties': {
            'facet_ids': {'items': {'enum': allowed} if allowed else {'not': {}}}}}})
        for facet in facets:
            if facet['scope_kind'] == 'COUNTEREVIDENCE':
                condition = _matches(company, item)
                condition['properties']['facet_ids'] = {'contains': {'const': facet['facet_id']}}
                condition['required'].append('facet_ids')
                use['allOf'].append({'if': condition,
                                    'then': {'properties': {'role': {'enum': COUNTER_ROLES}}}})
        condition = _matches(company, item)
        condition['properties']['status'] = {'const': 'OPEN'}
        condition['required'].append('status')
        schema['allOf'].append({'if': {'properties': {'answer_item_evaluations': {'contains': condition}},
                                     'required': ['answer_item_evaluations']},
                               'then': _needs(_related(company, [item]))})
        # Frozen requirements are locator hints, not acquired/used facts. Keep only
        # missing facets and compact page identities; never duplicate source bodies.
        coverage = payload['prepared_coverage'].get(company + ':' + item, {})
        missing = set(coverage.get('missing_facets', []))
        for facet in facets:
            if facet['facet_id'] not in missing:
                continue
            pages = sorted({(r['document_id'], r['pdf_page'])
                            for alternative in facet['alternatives'] for r in alternative})
            locators = []
            for record in packet['records']:
                if record['lifecycle'] != 'CURRENT' or record['payload']['kind'] != 'EVIDENCE':
                    continue
                if any(any(loc.get('document_id') == doc and abs(loc['pdf_page'] - page) <= 1
                           for doc, page in pages) for loc in record['payload']['locators'][:1]):
                    locators.append(record['ref'])
            candidates.append({'company_id': company, 'item_id': item, 'facet_id': facet['facet_id'],
                'query_hint': facet['description'], 'registered_pages': [list(p) for p in pages],
                'extension_locator_refs': locators,
                'authority': 'CANDIDATE_ONLY_ROUTER_AND_BUDGET_MUST_ADMIT'})
            if activation is not None:
                candidates[-1]['activation_state'] = next(r['state'] for r in activation['snapshot']['results']
                    if (r['company_id'], r['item_id'], r['facet_id']) == (company, item, facet['facet_id']))
                candidates[-1]['condition_must_be_recomputed_for_actual_findings'] = True
    schema['x-followup-candidates'] = candidates
    originals = packet.get('research_needs', [])
    evaluations = schema['properties']['need_evaluations']
    evaluations.update(minItems=len(originals), maxItems=len(originals))
    if originals:
        need_evaluation['properties']['need_id']['enum'] = [n['local_id'] for n in originals]
    else:
        need_evaluation['properties']['need_id']['not'] = {}
    if originals:
        evaluations['allOf'] = [{'contains': {'properties': {'need_id': {'const': n['local_id']}},
                                             'required': ['need_id']}} for n in originals]
    for need in originals:
        condition = {'properties': {'need_id': {'const': need['local_id']}, 'status': {'const': 'OPEN'}},
                     'required': ['need_id', 'status']}
        schema['allOf'].append({'if': {'properties': {'need_evaluations': {'contains': condition}},
                                     'required': ['need_evaluations']},
                               'then': _needs(_related(need['company_id'], need.get('answer_item_ids', []),
                                                      need.get('answer_requirement_ids', [])))})
    return schema


def validate_decisions(packet, response):
    """OPEN requires a related successor; LIMITED still needs original validators."""
    needs = response['proposal']['needs']
    def related(company, items, requirements=()):
        return any(n['company_id'] == company and
                   (set(items).intersection(n.get('answer_item_ids', [])) if items else
                    set(requirements).intersection(n.get('answer_requirement_ids', []))) for n in needs)
    for evaluation in response['answer_item_evaluations']:
        if evaluation['status'] == 'OPEN' and not related(evaluation['company_id'], [evaluation['item_id']]):
            raise ValueError('OPEN问项缺少同公司同问项关联补查需求')
    originals = {n['local_id']: n for n in packet.get('research_needs', [])}
    for evaluation in response['need_evaluations']:
        if evaluation['status'] != 'OPEN':
            continue
        old = originals[evaluation['need_id']]
        if not related(old['company_id'], old.get('answer_item_ids', []), old.get('answer_requirement_ids', [])):
            raise ValueError('OPEN旧需求缺少关联补查需求')


def assess_followups(packet, projection, requirements, response, item_checks, view, *, registry):
    """Candidate C4 checks actual missing ranges, not query/description keywords.

    The normal response/graph validators still check legality of references and
    operations. This adds a range-bound successor decision, not tool execution,
    budget permission or semantic certification. It never creates a need.
    """
    from finresearch.workflow.evidence.context_evidence import acquisition_view, ref_key, records_by_ref
    evaluations = {(e['company_id'], e['item_id']): e for e in response['answer_item_evaluations']}
    checks = {(e['company_id'], e['item_id']): e for e in item_checks}
    parents = {i['item_id']: i['parent_requirement_id'] for i in packet['spec']['answer_items']}
    needs, errors, routes = response['proposal']['needs'], [], []
    sources = records_by_ref(packet)
    for requirement in requirements:
        company, item = requirement.company_id, requirement.item_id
        evaluation, adopted = evaluations[(company, item)], checks[(company, item)]
        required = set(adopted.get('required_for_full_answer_facets', ()))
        required.update(f.facet_id for f in requirement.facets if f.mandatory)
        available = acquisition_view(packet, requirement, registry=registry, active_facets=required)
        for slot in requirement.required_calculation_slots:
            if (slot in adopted['missing_calculation_slots']
                    and slot not in available['missing_calculation_slots']):
                routes.append({'company_id': company, 'item_id': item, 'facet_id': None,
                    'calculation_slot': slot, 'acquisition': 'COVERED', 'adoption': 'MISSING',
                    'decision': 'ADOPTION_REQUIRED_BEFORE_MORE_READS', 'successor_need_ids': []})
                if evaluation['status'] == 'OPEN':
                    errors.append(company + ':' + item + ':' + slot + ':ACQUIRED_NUMBER_NOT_ADOPTED')
        for facet in sorted(required):
            acquisition = available['facet_status'][facet]
            used = adopted['adopted_facet_status'].get(facet)
            route = {'company_id': company, 'item_id': item, 'facet_id': facet,
                     'acquisition': acquisition, 'adoption': used, 'successor_need_ids': []}
            if acquisition == 'COVERED' and used != 'COVERED':
                route['decision'] = 'ADOPTION_REQUIRED_BEFORE_MORE_READS'
                if evaluation['status'] == 'OPEN':
                    errors.append(company + ':' + item + ':' + facet + ':ACQUIRED_BUT_NOT_ADOPTED')
            elif evaluation['status'] != 'OPEN' or acquisition != 'MISSING':
                route['decision'] = 'NO_OPEN_LOCAL_READ_OBLIGATION'
            else:
                gap = next(g for g in available['gaps'] if g['facet_id'] == facet)
                # The router expands the first locator; another locator in a
                # multi-locator record cannot masquerade as its read anchor.
                local = []
                for alternative in gap['alternatives']:
                    scoped = []
                    for region in alternative:
                        anchors = []
                        for window in region['suggested_windows']:
                            ref = window['source_ref']
                            first = sources[ref_key(ref)]['payload']['locators'][0]
                            if (first['document_id'] == region['document_id']
                                    and abs(first['pdf_page'] - region['pdf_page']) <= 1):
                                anchors.append(ref)
                        scoped.append((region, anchors))
                    if scoped and all(anchors for _, anchors in scoped):
                        local.append(scoped)
                if not local:
                    route['decision'] = 'NO_PROVEN_REGISTERED_LOCAL_ROUTE'
                else:
                    matches = []
                    for alternative in local:
                        selected = []
                        for region, anchors in alternative:
                            bound = [n['local_id'] for n in needs
                                if n['kind'] == 'EXTEND_EXCERPT' and n['company_id'] == company
                                and item in n['answer_item_ids'] and parents[item] in n['answer_requirement_ids']
                                and n.get('locator_ref') in anchors
                                and any(ref in n['target_refs'] and (p := view.get(ref_key(ref))) is not None
                                    and p['kind'] == 'GAP' and p['company_id'] == company
                                    and p['status'] in {'OPEN', 'WAITING'}
                                    and parents[item] in p['answer_requirement_ids'] for ref in evaluation['gap_refs'])]
                            if not bound:
                                break
                            selected.append(sorted(bound)[0])
                        else:
                            matches.append(sorted(set(selected)))
                    if matches:
                        route.update(decision='MATCHED_REGISTERED_LOCAL_SUCCESSOR',
                                     successor_need_ids=min(matches, key=lambda m: (len(m), m)))
                    else:
                        route['decision'] = 'MISSING_RANGE_BOUND_SUCCESSOR'
                        errors.append(company + ':' + item + ':' + facet + ':OPEN_MISSING_RANGE_BOUND_SUCCESSOR')
            routes.append(route)
    return {'policy': FOLLOWUP, 'accepted': not errors, 'errors': sorted(set(errors)), 'item_routes': routes,
            'finding_namespace': 'ACCEPTED_RESPONSE', 'semantic_certification': False,
            'authority': 'REGISTERED_LOCAL_RANGE_ASSOCIATION_NOT_TOOL_OR_BUDGET_PERMISSION'}


# Input-only construction hints share the generation owner, not acceptance.
CONSTRUCTION_VERSION = 'context-finding-construction-2'
CONSTRUCTION_KEY = 'x-finding-construction'

CONSTRUCTION_INSTRUCTIONS = """
finding_construction是输入构造指南，不是响应新字段、研究事实或采用证明；输出仍只用原schema。
先逐问核对required_calculations：所有必需槽须进入finding_refs所指发现的真实依赖闭包。
单个NUMERIC现象只锚一个calculation_ref；写在reason/observation里的其他数值不构成采用。
可分别建立数值现象，也可通过合法JUDGMENT间接覆盖；不是强制一槽一结论，但闭包不能漏槽。
对每个必需事实面，covering_anchors给出一组实际交付且合起来覆盖登记范围的候选锚点。
单个DISCLOSURE现象只包含所选quote_id或source_slice_id的范围；不要把多个来源塞入reason，
再仅列进evidence_uses便声称采用充分。多来源先各建现象，将它们并列放入该问finding_refs，
或在合法JUDGMENT的phenomenon_refs/dependencies中明确连接，并按原规则填写relations。
evidence_uses的每个来源还须被其finding_ref实际使用；目录或本指南COVERED不代替该依赖。
COUNTEREVIDENCE须另核允许角色，并与finding_reviews.contribution一致；不要将支持与反证
一并标DESCRIBE。跨期综合或公司政策与审计程序不能靠一条单来源现象假装全部成立。
指南不判语义、不决定归因或条件真值。缺少候选不准编造；保持原OPEN/补查/有限规则。
JUDGMENT不是最终文章：statement只作定性推论，金额/百分比/比率留在登记NUMERIC或精确披露
现象中，由后续作者按数字槽成文。assertion_ceiling、limitations、qualifier.detail及unknowns
也不得自行写财务数量或未核实页码；允许的公司/财年标签仍按原校验，不删来源原文里的数字。
每条新建或修订JUDGMENT都必须有指向它的proposal.relations；QUALIFIED_SUPPORTED至少有一条
真实SUPPORT。phenomenon_refs/dependencies不是relations的替代。relations.source_ref只能选
实际交付的EVIDENCE/OBSERVATION/CALCULATION，不能填PHENOMENON或JUDGMENT；披露候选的
relation_source_refs列出合法原记录，不决定该来源支持或削弱何种结论。anchor仅复制quote_id、
source_slice_id或calculation_ref，不把指南的其他字段塞进响应anchor。
evidence_uses按finding_ref登记实际采用的原文范围；纯计算NUMERIC只锚计算，不为它填写evidence_uses。
同一问的原表由实际锚定quote/slice的DISCLOSURE承担，与NUMERIC并列进入finding_refs。即使计算输入
来自同一页，也不能把该引文重复挂到未锚定精确原文的NUMERIC。
NUMERIC现象的boundary用REGISTERED_CALCULATION、NOT_APPLICABLE和DETERMINISTIC_CALCULATION；
它不是公司/审计师的外部陈述。JUDGMENT即使依赖计算也不是NUMERIC现象，不得标REGISTERED_CALCULATION。
其余fact_kind与attribution.fact_type按指南共享映射一致填写，归因由实际原文和论断决定，不能机械套用。
覆盖组合必须整组进入实际依赖：两个现象重复锚同一段第一条说明不能代替未采用的后续说明。
""".strip()


def refine_construction_schema(schema):
    """Mirror necessary existing business constraints, never accept a graph.

    JSON Schema cannot join arbitrary new local IDs to relations. The aggregate
    implications below are necessary conditions only; the original per-target
    business validator remains authoritative.
    """
    from finresearch.workflow.analysis.context_attribution import KINDS
    schema = copy.deepcopy(schema)
    definitions = schema['$defs']
    fields = definitions['Judgment']['properties']
    fields['statement']['description'] = '只作定性推论；财务数量留在锚定现象和作者数字槽，不在判断中重写。'
    for field in ('assertion_ceiling', 'limitations'):
        fields[field]['description'] = '定性边界，不含自行书写的财务数量或未核实页码。'
    definitions['EvidenceRelation']['description'] = (
        '每条新建/修订判断须有对应关系；充分支持判断至少一条真实SUPPORT。'
        'source_ref只选实际交付的EVIDENCE/OBSERVATION/CALCULATION，不能选现象或判断。')
    boundary = definitions['FindingBoundary']
    boundary.setdefault('allOf', []).extend(
        {'if': {'properties': {'attribution': {'properties': {'fact_type': {'const': kind}},
                    'required': ['fact_type']}}, 'required': ['attribution']},
         'then': {'properties': {'fact_kind': {'const': coarse}}, 'required': ['fact_kind']}}
        for kind, coarse in sorted(KINDS.items()))
    for supported in (False, True):
        judgment = {'kind': {'const': 'JUDGMENT'}}
        if supported:
            judgment['status'] = {'const': 'QUALIFIED_SUPPORTED'}
        condition = {'properties': {'payload': {'properties': judgment, 'required': list(judgment)}},
                     'required': ['payload']}
        relations = ({'contains': {'properties': {'relation': {'const': 'SUPPORT'}},
                                  'required': ['relation']}} if supported else {'minItems': 1})
        schema.setdefault('allOf', []).append({
            'if': {'properties': {'proposal': {'properties': {'mutations': {'contains': condition}},
                                              'required': ['mutations']}}, 'required': ['proposal']},
            'then': {'properties': {'proposal': {'properties': {'relations': relations},
                                                'required': ['relations']}}, 'required': ['proposal']}})
    return schema


def _construction_cover(required, candidates):
    """Deterministic greedy exact-cell cover, not globally minimum or semantic."""
    remaining = set(required)
    selected = []
    matching = {h: {p for p, char in cells.items() if required.get(p) == char}
                for h, cells in candidates.items()}
    while remaining:
        choices = [h for h, covered in matching.items() if covered & remaining]
        if not choices:
            return None
        # Maximise newly covered registered cells, then prefer the smaller
        # delivered region; equal QUOTE/SOURCE_SLICE ties use stable handles.
        best = min(choices, key=lambda h: (-len(matching[h] & remaining), len(candidates[h]), h))
        selected.append(best)
        remaining -= matching[best]
    return selected


def build_construction_guide(packet, registry, manifest, source_slices, catalog):
    registry = EvidenceRegistry.model_validate(registry)
    if (catalog['contract_revision'] != CATALOG_VERSION
            or catalog['canonical_packet_sha256'] != stable_sha256(packet)
            or catalog['registry_sha256'] != stable_sha256(registry.model_dump(mode='json'))
            or catalog['manifest_sha256'] != stable_sha256(manifest)):
        raise ValueError('Finding construction requires the original bound fact catalog')
    lookup = _registry(registry, packet=packet)
    delivered = {ref_key(r) for r in manifest['record_refs']}
    quotes = {q['quote_id']: q for q in packet['quote_units']}
    cells, anchors = {}, {}
    for handle, entry in catalog['sources'].items():
        kind, identifier = entry['source_kind'], entry['source_id']
        if handle != kind + ':' + identifier:
            raise ValueError('Finding construction source handle changed')
        if kind == 'QUOTE':
            if identifier not in manifest['anchor_quote_ids']:
                raise ValueError('Finding construction quote was not projected')
            quote = quotes[identifier]
            if quote['completeness'] != 'COMPLETE':
                raise ValueError('Finding construction requires complete quote anchors')
            parts = [_slice(packet, r) for r in quote_ranges(packet, quote)]
            anchors[handle] = {'quote_id': identifier}
        elif kind == 'SOURCE_SLICE':
            if identifier not in manifest['source_slice_ids']:
                raise ValueError('Finding construction slice was not projected')
            source = SourceSlice.model_validate(source_slices[identifier])
            if source != _slice(packet, source.origin):
                raise ValueError('Finding construction slice differs from canonical source')
            parts = [source]
            anchors[handle] = {'source_slice_id': identifier}
        else:
            raise ValueError('Unknown finding construction source kind')
        if any(ref_key(s.origin.source_ref) not in delivered for s in parts):
            raise ValueError('Finding construction source record was not delivered')
        anchors[handle]['relation_source_refs'] = sorted(
            {ref_key(s.origin.source_ref): s.origin.source_ref.model_dump(mode='json')
             for s in parts}.values(), key=stable_sha256)
        cells[handle] = _union(_cells(s) for s in parts)

    numeric = {}
    for record in packet['records']:
        payload = record['payload']
        if (ref_key(record['ref']) in delivered and record['lifecycle'] == 'CURRENT'
                and payload['kind'] == 'CALCULATION' and payload['calculation']['status'] == 'VALID'
                and payload['calculation']['company_id'] == packet['company_id']):
            numeric.setdefault(payload['slot'], []).append({'calculation_ref': record['ref']})
    result = []
    for requirement in registry.requirements:
        if requirement.company_id != packet['company_id']:
            raise ValueError('Finding construction requirement belongs to another company')
        key = requirement.company_id + ':' + requirement.item_id
        item_catalog = catalog['items'][key]
        item = {'company_id': requirement.company_id, 'item_id': requirement.item_id,
                'required_calculations': [
                    {'slot': slot, 'available_anchors': sorted(numeric.get(slot, []), key=stable_sha256),
                     'availability': 'DELIVERED_VALID' if numeric.get(slot) else 'NO_DELIVERED_VALID_ANCHOR'}
                    for slot in sorted(requirement.required_calculation_slots)], 'facets': []}
        for facet in requirement.facets:
            existing = item_catalog['facets'][facet.facet_id]
            alternatives = []
            for group, combination in zip(facet.alternatives, existing['alternatives'], strict=True):
                required = _required(packet, group, lookup)
                candidates = {h: cells[h] for h in combination['source_handles']}
                selected = _construction_cover(required, candidates) if combination['range_state'] == 'COVERED' else None
                if combination['range_state'] == 'COVERED' and selected is None:
                    raise ValueError('Finding construction cannot reproduce catalog coverage')
                alternatives.append({'combination_id': combination['combination_id'],
                    'range_state': combination['range_state'],
                    'covering_anchors': [anchors[h] for h in selected] if selected is not None else []})
            item['facets'].append({'facet_id': facet.facet_id, 'mandatory': facet.mandatory,
                'scope_kind': facet.scope_kind, 'selection_state': existing['selection_state'],
                'activation_state': existing['activation_state'], 'allowed_roles': existing['allowed_roles'],
                'alternatives': alternatives})
        result.append(item)
    from finresearch.workflow.analysis.context_attribution import KINDS
    return copy.deepcopy({'contract_revision': CONSTRUCTION_VERSION,
            'authority': 'INPUT_CONSTRUCTION_SUGGESTIONS_NOT_FINDINGS_OR_ADOPTION',
            'cover_method': 'DETERMINISTIC_GREEDY_EXACT_CELLS_NOT_MINIMUM_OR_SEMANTIC_CERTIFICATION',
            'fact_type_to_fact_kind': KINDS,
            'items': result, 'semantic_certification': False})
