"""U3b mechanical validation. Never certify disclosure truth or causal support."""
import re
from finresearch.contracts.analysis_v2 import AnalysisResponse, ValidationReport
from finresearch.contracts.research_v2 import ConfirmedPlanningContext
from finresearch.storage.research_store_v2 import references
from finresearch.workflow.projection.analysis_packets import ref_key, owner, direction, numeric_statement, delivered_need_basis


def metadata_spacing(text):
    """Normalize Chinese calendar typography on the checking copy only."""
    return re.sub(r'(?<=\d)[ \t\u3000]+(?=[年月日])|(?<=[年月])[ \t\u3000]+(?=\d)', '', text)


_SOURCE_LABEL = re.compile(
    r'(?:《(?P<title>[^《》\n]{1,120})》[ \t\u3000]*)?'
    r'(?:PDF[ \t\u3000]*)?第[ \t\u3000]*(?P<page>[1-9][0-9]*)[ \t\u3000]*页'
    r'(?:[ \t\u3000]*[“「](?P<table>[1-9][0-9]*[、.．][^”」\n]{1,50}'
    r'|(?:合并|母公司)(?:资产负债表|利润表|现金流量表))[”」])?'
)


def screen_source_labels(text, locations, known_locations):
    """Remove only page and heading labels tied to an actual adopted range."""
    if not locations or '页' not in text:
        return text

    def identity(loc):
        return loc.document_id, loc.document_sha256, loc.snapshot_id

    titles = {}
    for loc in known_locations:
        if loc.line_start == 1:
            first = metadata_spacing(loc.text.splitlines()[0].strip())
            titles.setdefault(identity(loc), set()).update((first, first.removesuffix('全文')))

    def match_heading(loc, table):
        for line in loc.text.splitlines():
            line = line.strip()
            if table == line or table == re.sub(r'^[1-9][0-9]*[、.．][ \t]*', '', line):
                return True
        return False

    def match_title(loc, title, left):
        names = titles.get(identity(loc), ())
        if title in names:
            return True
        if not re.fullmatch(r'[1-2][0-9]{3}年年度报告(?:全文)?', title):
            return False
        for name in names:
            if not name.endswith(title):
                continue
            issuer = name[:-len(title)].rstrip()
            for length in range(4, len(issuer) + 1):
                alias = issuer[:length]
                if left.endswith(alias) and (len(left) == length or re.search(
                        r'(?:[。；：，、]|出自|来自|取自|见|依据|根据|取|选取|采用|查阅|核对|定位到|定位于|列于|参考|参见|摘自|引自)$', left[:-length].rstrip())):
                    return True
        return False

    def screen(match):
        title, table = match['title'], match['table']
        documents = {
            identity(loc) for loc in locations
            if loc.pdf_page == int(match['page'])
            and (title is None or match_title(loc, metadata_spacing(title), text[:match.start()].rstrip()))
            and (table is None or match_heading(loc, table))
        }
        return (title or '') if len(documents) == 1 else match.group()

    return _SOURCE_LABEL.sub(screen, text)


def is_qualitative_judgment(statement, company, fiscal_years):
    """Allow identity/year labels, while financial quantities need typed anchors."""
    remainder = re.sub(r"(?<![A-Z0-9])"+re.escape(company)+r"(?![A-Z0-9])", "", statement)
    years = "(?:"+"|".join(str(year) for year in fiscal_years)+")"
    remainder = re.sub(r"(?<!\d)"+years+r"(?:\s*[、，,和及—–至/~-]\s*"+years+r")?\s*年", "", remainder)
    return re.search(r"\d|百分之[零一二三四五六七八九十百]+|[零一二两三四五六七八九十百千万亿半]+"
                     r"(?:元|个百分点|%|倍|成(?!本|品|果|交))", remainder) is None


def is_qualitative_qualifier(detail, company, fiscal_years, refs, view, *, as_of=None):
    """Allow page labels only when verified by the actual bound source closure.

    `view` maps typed version keys to delivered/current payloads. This removes
    locator metadata for the quantity screen only; rendered text is unchanged.
    Unverified page labels and all financial quantities remain subject to the
    ordinary screen. No lookup outside the frozen evidence is permitted.
    """
    pages, seen, pending = set(), set(), list(refs)
    while pending:
        ref = pending.pop(); key = ref_key(ref)
        if key in seen or key not in view:
            continue
        seen.add(key); payload = view[key]
        if payload.kind == 'EVIDENCE' and payload.company_id == company:
            pages.update(loc.pdf_page for loc in payload.locators)
        pending.extend(references(payload.model_dump(mode='json')))
    screened = re.sub(r'(?:第)?(\d+)\s*页',
        lambda m: '' if int(m.group(1)) in pages else m.group(0), detail)
    if as_of is not None:
        from finresearch.contracts.research_v2 import calendar_date
        cutoff = calendar_date(as_of)
        # Only an explicitly labelled, exact frozen cutoff is metadata. Other
        # dates and financial quantities still require their ordinary anchors.
        month = rf'0?{cutoff.month}' if cutoff.month < 10 else str(cutoff.month)
        day = rf'0?{cutoff.day}' if cutoff.day < 10 else str(cutoff.day)
        chinese = rf'{cutoff.year}年{month}月{day}日'
        iso = re.escape(cutoff.strftime('%Y-%m-%d'))
        screened = re.sub(r'(?:截至|截止(?:到|于)?)\s*(?:' + chinese + '|' + iso + r')(?!\d)', '', screened)
    return is_qualitative_judgment(screened, company, fiscal_years)


def _candidate_environment(prepared, response):
    """Original typed input/binding environment, shared without new authority."""
    from finresearch.contracts.execution import artifact_capabilities
    quality = artifact_capabilities(prepared.packet, 'ANALYSIS').quality
    if quality:
        from finresearch.contracts.quality_v1 import AnalysisResponseQuality
        response = AnalysisResponseQuality.model_validate(response)
    else:
        response = AnalysisResponse.model_validate(response)
    packet, proposal = prepared.packet, response.proposal
    errors = []
    try:
        planning_context = ConfirmedPlanningContext.model_validate(packet.planning_context)
        if (planning_context.request_id, planning_context.goal_version, planning_context.spec_sha256) != (
                packet.spec.request.request_id, packet.spec.goal_version, packet.spec.digest):
            errors.append("确认规划上下文不属于当前目标")
    except ValueError:
        errors.append("确认规划上下文缺失或摘要损坏")
    if (proposal.packet_sha256, proposal.input_revision, proposal.operation_id) != (
            prepared.identity.packet_sha256, packet.input_revision, prepared.operation_id):
        errors.append("提案未回显实际消息绑定")
    view = {ref_key(r.ref): r.payload for r in packet.records if r.lifecycle == "CURRENT"}
    heads = {ref_key(r.ref): r for r in packet.records}
    local = {}
    for mutation in proposal.mutations:
        if mutation.operation == "CREATE":
            key = (mutation.local_id, 1, mutation.payload.kind)
            if key in local or any(k[0] == mutation.local_id for k in heads):
                errors.append("重复/冒用局部ID")
            local[key] = mutation.payload
        else:
            key = ref_key(mutation.target)
            if key not in heads:
                errors.append("更新目标未交付")
            if mutation.operation == "REVISE":
                local[(mutation.target.record_id, mutation.target.version + 1, mutation.payload.kind)] = mutation.payload
            if mutation.operation in {"REVISE", "WITHDRAW"}:
                view.pop(key, None)
        if mutation.payload is not None and mutation.payload.company_id != packet.company_id:
            errors.append("模型修改跨公司")
    combined = view | local

    def get(ref, kind=None):
        p = combined.get(ref_key(ref))
        if p is None or kind and p.kind != kind:
            errors.append("未知/过期/未交付引用或类型不符：" + ref.record_id)
            return None
        return p

    for ref in proposal.reviewed_refs:
        if ref_key(ref) not in heads:
            errors.append("审阅清单未交付")
    return quality, response, packet, proposal, heads, local, combined, get, errors


def _validate_findings(packet, response, proposal, heads, local, combined, get, errors,
                       *, quality, qualitative_judgments, context, observation_boundary=None):
    """Original finding/anchor/relation rules; final aggregate checks stay outside."""
    for p in local.values():
        if (qualitative_judgments or quality) and p.kind=="JUDGMENT" and not is_qualitative_judgment(p.statement,packet.company_id,packet.spec.scope.fiscal_years):
            errors.append("LIVE判断只能定性；数量须用登记计算或精确披露锚定")
        for ref in references(p.model_dump(mode="json")):
            get(ref)
        if p.fiscal_year not in packet.spec.scope.fiscal_years:
            errors.append("模型财年越界")
        if p.kind == "GAP":
            reqs = {r.requirement_id for r in packet.spec.answer_requirements}
            if not set(p.answer_requirement_ids) <= reqs:
                errors.append("缺口关联未知回答要求")
            if any(not any(k[0] == rid for k in combined) for rid in p.affected_record_ids):
                errors.append("缺口影响未交付/跨公司对象")
            if p.status == "RESOLVED" and not p.resolution_evaluation:
                errors.append("关闭缺口缺少评价")

    numerical, disclosed = {}, {}
    for claim in response.numeric_claims:
        phenomenon = get(claim.phenomenon_ref, "PHENOMENON")
        calc = get(claim.calculation_ref, "CALCULATION")
        key = ref_key(claim.phenomenon_ref)
        if key in numerical:
            errors.append("数值锚点重复")
        numerical[key] = claim
        if calc is None or phenomenon is None:
            continue
        c = calc.calculation
        if (claim.comparison_period, claim.value, claim.output_unit, claim.status, claim.direction) != (
                c.comparison_period, c.value, c.output_unit, c.status, direction(c)):
            errors.append("数值锚点方向/数值/单位/期间/有效性与登记计算不符")
        if c.company_id != phenomenon.company_id or phenomenon.fiscal_year != c.comparison_period[-1]:
            errors.append("数值锚点公司/现象财年不符")
        if claim.calculation_ref not in phenomenon.dependencies:
            errors.append("数值锚点未列入依赖")
        record = heads.get(ref_key(claim.calculation_ref))
        if record is None or phenomenon.statement != numeric_statement(record):
            errors.append("数值句必须与登记数值模板完全一致")
    observations = observation_boundary if isinstance(observation_boundary, tuple) else (
        (observation_boundary,) if observation_boundary is not None else ())
    for anchor in observations:
        key = ref_key(anchor.finding_ref)
        phenomenon = get(anchor.finding_ref, "PHENOMENON")
        origin = get(anchor.observation_ref, "OBSERVATION")
        if (key not in local or key in numerical or phenomenon is None or origin is None
                or phenomenon.phenomenon_type != "NUMERIC" or phenomenon.dependencies != (anchor.observation_ref,)
                or phenomenon.company_id != origin.observation.company_id
                or phenomenon.fiscal_year != origin.observation.fiscal_year
                or anchor.known_facts != (phenomenon.statement,)):
            errors.append("程序派生的单值现象未绑定同公司同年度的当前观察")
        else:
            numerical[key] = anchor
    for claim in response.disclosure_claims:
        p = get(claim.phenomenon_ref, "PHENOMENON")
        if quality:
            # Separate registered SourceSlice path; never relabel a legacy unit
            # COMPLETE or change the canonical packet to satisfy its validator.
            if context is not None and claim.quote_id in context['projection']['payload']['source_slices']:
                from finresearch.workflow.analysis.context_analysis import slice_catalog
                from finresearch.workflow.evidence.evidence_units import issuer_prefix
                source = slice_catalog(context)[claim.quote_id]
                key = ref_key(claim.phenomenon_ref)
                if key in disclosed:
                    errors.append('披露锚点重复')
                disclosed[key] = claim
                if (claim.quote != source.text or claim.issuer != source.issuer or p is None
                        or p.statement != issuer_prefix(source.issuer) + source.text
                        or source.origin.source_ref not in p.dependencies
                        or p.company_id != source.company_id or p.fiscal_year != source.fiscal_year):
                    errors.append('披露必须精确绑定实际交付SourceSlice、主体及报告财年')
                continue
            unit = next((u for u in packet.quote_units if u.quote_id == claim.quote_id), None)
            if unit is None or claim.quote != unit.raw_quote or claim.issuer != unit.issuer:
                errors.append('引文单元/归属与实际交付不符')
                continue
            key = ref_key(claim.phenomenon_ref)
            if key in disclosed:
                errors.append('披露锚点重复')
            disclosed[key] = claim
            from finresearch.workflow.evidence.evidence_units import verify_unit, issuer_prefix
            try:
                verify_unit(unit, packet.records, sections=packet.source_sections, page_line_counts=packet.page_line_counts)
            except ValueError as exc:
                errors.append(str(exc))
            if p is not None and (p.statement != issuer_prefix(unit.issuer) + unit.raw_quote or
                    not set(unit.source_refs) <= set(p.dependencies)):
                errors.append('披露必须精确绑定完整原文及程序归属')
            continue
        source = get(claim.source_ref, "EVIDENCE")
        key = ref_key(claim.phenomenon_ref)
        if key in disclosed:
            errors.append("披露锚点重复")
        disclosed[key] = claim
        if source is None or p is None:
            continue
        if claim.locator_index >= len(source.locators):
            errors.append("披露片段越界")
            continue
        if claim.quote not in source.locators[claim.locator_index].text:
            errors.append("披露引句不是实际交付原文")
        if source.company_id != p.company_id or source.fiscal_year != p.fiscal_year:
            errors.append("披露公司/报告财年不符")
        if claim.source_ref not in p.dependencies or p.statement != "公司披露：" + claim.quote:
            errors.append("披露必须精确归属公司自述；解释放入限定判断")
    for key, p in local.items():
        if p.kind == "PHENOMENON":
            if p.phenomenon_type in {"NUMERIC", "COMPOSITE"} and key not in numerical:
                errors.append("数值现象缺少可核验锚点")
            if p.phenomenon_type in {"DISCLOSURE", "COMPOSITE"} and key not in disclosed:
                errors.append("披露现象缺少可核验锚点")
            if p.phenomenon_type == "COMPOSITE":
                errors.append("首版复合现象须拆成独立数值与披露现象，避免含糊混合句")
    related, relation_keys = {}, set()
    for relation in proposal.relations:
        key = (ref_key(relation.judgment_ref), ref_key(relation.source_ref), relation.locator_indexes)
        if relation.source_fact_ref is not None:
            key = (*key, ref_key(relation.source_fact_ref))
        if key in relation_keys:
            errors.append("同一证据关系重复/冲突评价")
        relation_keys.add(key)
        judgment = get(relation.judgment_ref, "JUDGMENT")
        source = get(relation.source_ref)
        if relation.evaluation_source != "MODEL_SELF":
            errors.append("AI不得伪装独立审核")
        if source is None or judgment is None:
            continue
        if relation.source_fact_ref is not None:
            fact = get(relation.source_fact_ref, 'PHENOMENON')
            if (fact is None or fact.company_id != judgment.company_id
                    or relation.source_ref not in fact.dependencies
                    or relation.source_fact_ref not in judgment.phenomenon_refs):
                errors.append('来源事实不属于判断的实际来源输入')
        obj = source.observation if source.kind == "OBSERVATION" else source.calculation if source.kind == "CALCULATION" else source
        if getattr(obj, "company_id", None) != packet.company_id or judgment.company_id != packet.company_id:
            errors.append("关系跨公司")
        if relation.locator_indexes and (source.kind != "EVIDENCE" or max(relation.locator_indexes) >= len(source.locators)):
            errors.append("关系片段越界")
        related.setdefault(ref_key(relation.judgment_ref), []).append(relation.relation)
    for key, p in local.items():
        if p.kind == "JUDGMENT":
            rels = related.get(key, [])
            if not rels or p.status == "QUALIFIED_SUPPORTED" and "SUPPORT" not in rels:
                errors.append("判断缺少证据关系/合格支持")
            if p.status == "QUALIFIED_SUPPORTED" and any(combined.get(ref_key(g)) and combined[ref_key(g)].status in {"OPEN", "WAITING"} for g in p.gap_refs):
                errors.append("未决缺口与充分判断冲突")


def _check_scoped_context(prepared, packet, context, errors):
    """Both scoped consumers require the same full original C3 identity."""
    from finresearch.workflow.projection.context_projection import validate_projection
    raw = packet.model_dump(mode='json')
    projection = context['projection']
    if (context['canonical_packet'] != raw or projection['status'] != 'READY'
            or prepared.identity.role != 'ANALYSIS'
            or prepared.identity.packet_sha256 != projection['identity']['canonical_packet_sha256']
            or prepared.identity.prompt_sha256 != projection['identity']['messages_sha256']
            or prepared.identity.schema_sha256 != projection['identity']['schema_sha256']):
        errors.append('Scoped validation requires the actual complete ready C3 for this packet')
    else:
        try:
            validate_projection(context['projection'], raw, context['registry']['requirements'], registry=context['registry'])
        except ValueError:
            errors.append('Scoped validation original C3 integrity failed')


def validate_finding_scope(prepared, response, finding_refs, *, context):
    """Run the exact original finding mechanics over an explicit local closure.

    No packet/spec/source is shortened. This report cannot substitute for
    validate_response, per-item adoption, graph/CAS or semantic verification.
    The consumer must bind raw candidate eligibility before using it.
    """
    from finresearch.contracts.research_v2 import VersionRef
    quality, response, packet, proposal, heads, local, combined, get, errors = _candidate_environment(prepared, response)
    requested = tuple(VersionRef.model_validate(ref) for ref in finding_refs)
    keys = {ref_key(ref) for ref in requested}
    finding_kinds = {'PHENOMENON', 'JUDGMENT', 'GAP'}
    if (not requested or len(keys) != len(requested) or not keys <= set(local)
            or any(ref.kind not in finding_kinds for ref in requested)):
        errors.append('Scoped validation requires unique explicitly selected local findings')
    _check_scoped_context(prepared, packet, context, errors)
    binding_errors = tuple(dict.fromkeys(errors))
    reached, pending = set(), list(keys)
    if not binding_errors:
        while pending:
            key = pending.pop()
            if key in reached:
                continue
            payload = combined.get(key)
            if payload is None:
                errors.append('Scoped finding closure contains an unavailable reference')
                continue
            reached.add(key)
            pending.extend(ref_key(ref) for ref in references(payload.model_dump(mode='json')))
        selected = {key: payload for key, payload in local.items() if key in reached}
        if any(payload.kind not in finding_kinds for payload in selected.values()):
            errors.append('Scoped finding closure cannot create new source records')
        scoped_response = response.model_copy(update={
            'numeric_claims': tuple(c for c in response.numeric_claims if ref_key(c.phenomenon_ref) in selected),
            'disclosure_claims': tuple(c for c in response.disclosure_claims if ref_key(c.phenomenon_ref) in selected)})
        scoped_proposal = proposal.model_copy(update={
            'relations': tuple(r for r in proposal.relations if ref_key(r.judgment_ref) in selected)})
        _validate_findings(packet, scoped_response, scoped_proposal, heads, selected, combined, get, errors,
                           quality=quality, qualitative_judgments=True, context=context)
    return {'contract_revision': 'scoped_finding_mechanics_1',
        'finding_refs': [ref.model_dump(mode='json') for ref in requested],
        'checked_local_refs': [{'record_id': key[0], 'version': key[1], 'kind': key[2]}
                               for key in sorted(reached & set(local))],
        'scope_accepted': not errors, 'identity_and_context_checks_passed': not binding_errors,
        'errors': list(dict.fromkeys(errors)), 'full_response_accepted': False,
        'not_checked': ['GLOBAL_CARD_DISPOSITIONS', 'NEEDS_AND_DECISIONS', 'ITEM_AND_PARENT_SUFFICIENCY',
                        'QUALITY_LINKS_AND_ATTRIBUTION', 'ADOPTION', 'GRAPH_AND_CAS', 'SEMANTICS'],
        'execution_allowed': False, 'reuse_authorized': False}


def validate_item_scope(prepared, response, item_keys, *, context):
    """Original finding/content rules for explicit items; full C3 stays intact.

    Parent/global-stop decisions and adoption are separate. Combined here is
    the checking scope, not a replacement canonical packet or source catalog.
    """
    quality, response, packet, proposal, heads, local, combined, get, errors = _candidate_environment(prepared, response)
    _check_scoped_context(prepared, packet, context, errors)
    keys = tuple(tuple(k) for k in item_keys)
    expected = {(packet.company_id, i.item_id) for i in packet.spec.answer_items if packet.company_id in i.company_ids}
    actual = [(e.company_id, e.item_id) for e in response.answer_item_evaluations]
    if (not quality or not keys or len(set(keys)) != len(keys) or not set(keys) <= expected
            or len(actual) != len(set(actual)) or set(actual) != set(keys)):
        errors.append('Scoped item checks require exact unique actual item evaluations')
    if response.requirement_evaluations or proposal.stop_reason is not None or response.need_evaluations:
        errors.append('Scoped item checks cannot impersonate parent, stop or need evaluations')
    binding_errors = tuple(dict.fromkeys(errors))
    finding_report = None
    checked = {}
    if not binding_errors:
        local_refs = [{'record_id': k[0], 'version': k[1], 'kind': k[2]} for k in sorted(local)]
        if local_refs:
            finding_report = validate_finding_scope(prepared, response, local_refs, context=context)
            errors.extend(finding_report['errors'])
        pending = [r for e in response.answer_item_evaluations for r in
            (*e.finding_refs, *e.basis_refs, *e.gap_refs, *(r for q in e.limitation_requirements for r in q.refs))]
        pending.extend(ref for need in proposal.needs for ref in references(need.model_dump(mode='json')))
        # All new local definitions in this explicit view remain checked, even
        # when used only by a GAP affected-record declaration.
        from finresearch.contracts.research_v2 import VersionRef
        pending.extend(VersionRef.model_validate(r) for r in local_refs)
        while pending:
            ref = pending.pop()
            key = ref_key(ref)
            if key in checked:
                continue
            payload = get(ref)
            if payload is not None:
                checked[key] = payload
                pending.extend(references(payload.model_dump(mode='json')))
        _validate_quality_links(packet, response, checked, errors, context=context, item_keys=keys)
    return {'contract_revision': 'scoped_item_mechanics_1', 'item_keys': keys,
        'identity_and_context_checks_passed': not binding_errors, 'finding_report': finding_report,
        'checked_refs': [{'record_id': k[0], 'version': k[1], 'kind': k[2]} for k in sorted(checked)],
        'scope_accepted': not errors, 'errors': list(dict.fromkeys(errors)),
        'full_response_accepted': False, 'execution_allowed': False, 'reuse_authorized': False,
        'not_checked': ['ADOPTION_AND_ATTRIBUTION', 'GLOBAL_CARD_DISPOSITIONS', 'NEEDS_AND_DECISIONS',
                        'PARENT_SUFFICIENCY_AND_STOP', 'GRAPH_AND_CAS', 'SEMANTICS', 'BINDING_FRESHNESS_FOR_REUSE']}


def validate_response(prepared, response, *, qualitative_judgments=False, context=None, observation_boundary=None):
    """Check packet identity/scope, exact anchors, quotes and sufficiency links.

    Inputs are the actual delivered packet and strict parsed response. Output is
    a report only; graph/CAS/duplicate validation remains the U1 store's job.
    """
    quality, response, packet, proposal, heads, local, combined, get, errors = _candidate_environment(prepared, response)
    # Every live head needs an explicit disposition, including STALE cards and
    # cards with no edge to new evidence. WITHDRAWN heads remain audit context:
    # the reference binder forbids targeting them, so cannot demand retraction
    # again in each subsequent round.
    card_refs = {ref_key(r.ref) for r in packet.records
                 if r.payload.kind in {"PHENOMENON", "JUDGMENT", "GAP"} and r.lifecycle != "WITHDRAWN"}
    targeted = {ref_key(m.target) for m in proposal.mutations if m.target is not None}
    if not card_refs <= targeted:
        errors.append("同公司既有卡片缺少KEEP/REVISE/WITHDRAW评价")
    _validate_findings(packet, response, proposal, heads, local, combined, get, errors,
                       quality=quality, qualitative_judgments=qualitative_judgments, context=context,
                       observation_boundary=observation_boundary)
    for need in proposal.needs:
        if need.company_id != packet.company_id:
            errors.append("补查公司越界")
        for ref in (*need.target_refs, *((need.locator_ref,) if need.locator_ref else ())):
            get(ref)
        if not set(need.answer_requirement_ids) <= {r.requirement_id for r in packet.spec.answer_requirements}:
            errors.append("补查关联未知回答要求")
        if not need.answer_requirement_ids:
            errors.append("补查缺少回答要求")
    if len({n.local_id for n in proposal.needs}) != len(proposal.needs):
        errors.append("补查需求ID重复")
    original_needs = {n.local_id:n for n in packet.research_needs}
    if len({e.need_id for e in response.need_evaluations}) != len(response.need_evaluations) or {e.need_id for e in response.need_evaluations} != set(original_needs):
        errors.append("增量需求逐条评价缺失/重复/越界")
    for e in response.need_evaluations:
        need = original_needs.get(e.need_id)
        for ref in e.basis_refs:
            get(ref)
        if need is None:
            continue
        candidates = delivered_need_basis(packet, need)
        if e.status == "SATISFIED" and (not e.basis_refs or not any(ref in e.basis_refs for ref in candidates)):
            errors.append("取得失败/未交付资料不能满足增量需求")
        targets = [p for key,p in combined.items() if key[0] in {r.record_id for r in need.target_refs} and p.kind == "GAP"]
        if e.status == "SATISFIED" and any(p.status in {"OPEN","WAITING"} for p in targets):
            errors.append("需求满足与仍开放目标缺口冲突")
        if e.status == "OPEN" and not proposal.needs:
            errors.append("需求仍OPEN必须表达下一步合法需求")
    evals = response.requirement_evaluations
    expected_parents = {i.parent_requirement_id for i in packet.spec.answer_items if packet.company_id in i.company_ids} if quality else {r.requirement_id for r in packet.spec.answer_requirements}
    if len({e.requirement_id for e in evals}) != len(evals) or {e.requirement_id for e in evals} != expected_parents:
        errors.append("回答要求评价缺失/重复/越界")
    for e in evals:
        if any(c.company_id != packet.company_id for c in packet.coverage):
            errors.append("资料覆盖串公司或缺少公司身份")
        reached, pending = {}, list(e.basis_refs)
        while pending:
            ref = pending.pop()
            if ref_key(ref) in reached:
                continue
            p = get(ref)
            if p is not None:
                reached[ref_key(ref)] = p
                pending.extend(references(p.model_dump(mode="json")))
        slots = {p.slot for p in reached.values() if p.kind == "CALCULATION" and p.calculation.status == "VALID"}
        if e.status == "MET" and (not e.basis_refs or not set(packet.requirement_calculation_slots.get(e.requirement_id, ())) <= slots
                or not any(p.kind in {"EVIDENCE", "OBSERVATION", "CALCULATION"} for p in reached.values())):
            errors.append("充分性依据未覆盖协议最低计算槽")
        for ref in e.basis_refs:
            p = get(ref)
            if p and e.status == "MET" and p.kind == "CALCULATION" and p.calculation.status != "VALID":
                errors.append("不可比计算不能宣称要求完全满足")
        if e.status == "MET" and any(p.kind == "GAP" and p.status in {"OPEN", "WAITING"} and e.requirement_id in p.answer_requirement_ids for p in combined.values()):
            errors.append("未决缺口与回答充分性冲突")
        if e.status == "MET" and any(c.requirement_id == e.requirement_id and
                (c.blocking_need_ids or c.state in {"MISSING", "NO_HIT", "TOOL_FAILURE"}) for c in packet.coverage):
            errors.append("缺失资料不能声称完整回答")
    if proposal.needs and proposal.stop_reason is not None:
        errors.append("有补查需求不能同时宣称停止")
    if not proposal.needs and proposal.stop_reason not in {"ANSWER_REQUIREMENTS_MET", "NO_ACTIONABLE_GAP"}:
        errors.append("首轮无补查必须给出合法充分/限定停止原因")
    if not proposal.needs and any(p.kind == "GAP" and p.status in {"OPEN", "WAITING"} for p in combined.values()):
        errors.append("开放缺口不能无补查停止；不可补齐项须显式LIMITED")
    if proposal.stop_reason == "ANSWER_REQUIREMENTS_MET" and any(e.status != "MET" for e in evals):
        errors.append("停止原因与逐项充分性不一致")
    if proposal.stop_reason == "NO_ACTIONABLE_GAP" and any(e.status == "OPEN" for e in evals):
        errors.append("仍OPEN不得伪装无合法补查；须表达LIMITED及限制")
    if quality:
        validate_quality_links(packet, response, combined, errors, context=context)
    return ValidationReport(accepted=not errors, errors=tuple(dict.fromkeys(errors)))


def validate_quality_links(packet, response, combined, errors, *, context=None):
    return _validate_quality_links(packet, response, combined, errors, context=context)


def _validate_quality_links(packet, response, combined, errors, *, context=None, item_keys=None):
    """Q1 referential contract checks, not Q4 semantic inference certification."""
    items = {i.item_id: i for i in packet.spec.answer_items if packet.company_id in i.company_ids}
    evaluations = response.answer_item_evaluations
    keys = [e.item_id for e in evaluations]
    expected_items = set(items) if item_keys is None else {key[1] for key in item_keys}
    if len(keys) != len(set(keys)) or set(keys) != expected_items:
        errors.append('问项评价缺失、重复或越界')
    def closure(refs):
        found, pending = {}, list(refs)
        while pending:
            ref = pending.pop()
            key = ref_key(ref)
            if key in found:
                continue
            payload = combined.get(key)
            if payload is None:
                errors.append('问项评价引用未交付、过期或未知对象')
                continue
            found[key] = payload
            obj = payload.observation if payload.kind == 'OBSERVATION' else payload.calculation if payload.kind == 'CALCULATION' else payload
            if getattr(obj, 'company_id', None) != packet.company_id:
                errors.append('问项评价引用串公司')
            pending.extend(references(payload.model_dump(mode='json')))
        return found
    for e in evaluations:
        if e.company_id != packet.company_id:
            errors.append('问项评价公司不符')
        reached = closure((*e.finding_refs, *e.basis_refs, *e.gap_refs,
                           *(ref for q in e.limitation_requirements for ref in q.refs)))
        findings = closure(e.finding_refs)
        if e.status == 'ANSWERED':
            actual_basis = {k for k, p in findings.items() if p.kind in {'EVIDENCE', 'OBSERVATION', 'CALCULATION'}}
            if e.finding_refs and (not actual_basis or not {ref_key(r) for r in e.basis_refs} <= actual_basis):
                errors.append('问项依据未绑定发现的实际交付证据闭包')
            if any(p.kind == 'GAP' and p.status in {'OPEN', 'WAITING', 'LIMITED'} for p in reached.values()):
                errors.append('完整回答存在未决或有限缺口')
            # KEEP does not require repeating a disclosure anchor. Reconstruct
            # its binding from the actual immutable statement and unit catalog,
            # so an earlier partial quote cannot become ANSWERED by omission.
            from finresearch.workflow.evidence.evidence_units import issuer_prefix
            disclosure_findings = [p for p in findings.values() if p.kind == 'PHENOMENON' and p.phenomenon_type == 'DISCLOSURE']
            used_units = [u for p in disclosure_findings for u in packet.quote_units
                          if p.statement == issuer_prefix(u.issuer) + u.raw_quote and set(u.source_refs) <= set(p.dependencies)]
            registered = []
            if context is not None:
                from finresearch.workflow.analysis.context_analysis import slice_catalog
                registered = [s for p in disclosure_findings for s in slice_catalog(context).values()
                    if p.statement == issuer_prefix(s.issuer) + s.text and s.origin.source_ref in p.dependencies]
            if disclosure_findings and not used_units and not registered:
                errors.append('披露发现缺少当前实际引文绑定')
            if used_units and not registered and all(u.completeness != 'COMPLETE' for u in used_units) and not any(p.kind == 'CALCULATION' for p in findings.values()):
                errors.append('不完整引文不能单独形成完整核心回答')
    for p in combined.values():
        if p.kind == 'JUDGMENT' and not set(p.answer_item_ids) <= set(items):
            errors.append('判断关联未知或串公司问项')
    for n in response.proposal.needs:
        if n.origin != 'ANALYSIS_GAP' or not n.answer_item_ids or not set(n.answer_item_ids) <= set(items):
            errors.append('分析需求缺少合法问项/来源绑定')
    for e in response.need_evaluations:
        closure(e.finding_refs)
    for parent in response.requirement_evaluations:
        child = [e for e in evaluations if e.item_id in items and items[e.item_id].parent_requirement_id == parent.requirement_id and items[e.item_id].mandatory]
        if parent.status == 'MET' and any(e.status != 'ANSWERED' for e in child):
            errors.append('父要求满足与必答问项未回答冲突')
    if response.proposal.stop_reason == 'NO_ACTIONABLE_GAP' and any(e.status == 'OPEN' for e in evaluations):
        errors.append('仍OPEN的问项不能无需求停止；须明确LIMITED及限制')
    from finresearch.workflow.analysis.quality_analysis import check_content
    check_content(packet, response, combined, errors)
