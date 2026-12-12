"""Q4 same-call content contracts and inspectable semantic evidence.

Checks referential relevance, not economic causality. The returned review bundle
must be read against raw evidence; passing it is never independent certification.
"""
from finresearch.storage.research_store_v2 import references
from finresearch.workflow.projection.analysis_packets import ref_key

JUDGMENT_CLASS_GUIDANCE = """claim_class的含义：DESCRIPTIVE_RELATION用于有边界的事实、比较及审计背景/程序/意见描述；
ATTRIBUTED_EXPLANATION仅用于公司解释，必须有COMPANY_ATTRIBUTION限定；
MECHANISM_HYPOTHESIS用于未证实机制，必须有UNVERIFIED_MECHANISM限定。
审计师描述选DESCRIPTIVE_RELATION，在该finding.attribution中分别声明AUDITOR及对应AUDIT_*类型，保留AUDITOR_SCOPE和unknowns；
不能因“有外部说话者”就选公司解释类，也不能用审计限定替代公司解释限定或反向伪标公司。
status为INSUFFICIENT/UNVERIFIABLE须有MISSING_EVIDENCE，为CONFLICT须有CONFLICT限定。
limitations/unknowns的文字不能替代qualifier_requirements中的必需限定码。"""


def add_judgment_qualifier_rules(judgment, *, explain=False):
    """Expose native after-validation conditions; never change a response."""
    from finresearch.contracts.quality_v1 import JUDGMENT_QUALIFIER_RULES
    for field, value, code in JUDGMENT_QUALIFIER_RULES:
        judgment.setdefault('allOf', []).append({
            'if': {'required': [field], 'properties': {field: {'const': value}}},
            'then': {'required': ['qualifier_requirements'], 'properties': {
                'qualifier_requirements': {'contains': {'required': ['reason_code'],
                    'properties': {'reason_code': {'const': code}}}}}}})
    if explain:
        judgment['properties']['claim_class']['description'] = JUDGMENT_CLASS_GUIDANCE

QUALITY_ANALYSIS_PROMPT = """
输出前检查JUDGMENT的跨字段合同：ATTRIBUTED_EXPLANATION必须在qualifier_requirements
包含COMPANY_ATTRIBUTION，MECHANISM_HYPOTHESIS必须包含UNVERIFIED_MECHANISM；
status为INSUFFICIENT/UNVERIFIABLE还必须包含MISSING_EVIDENCE，为CONFLICT包含CONFLICT。
limitations中的文字不能替代这些结构化限定；每个限定填写实际detail及refs。
QUALIFIED_SUPPORTED必须有至少一条SUPPORT关系；只有CONTEXT关系不能标为有限支持。
无充分支持的经营机制保持假设/不足，并明确缺什么证据，不能为了通过合同把背景改成支持。
GAP没有answer_item_ids字段，只绑定answer_requirement_ids；逐问项在evaluation.gap_refs
引用它，needs则同时绑定answer_requirement_ids和answer_item_ids。不要跨对象复制字段。
每个JUDGMENT必须至少绑定一个有实际锚点的PHENOMENON，phenomenon_refs不能为空。
只有原文时先创建精确DISCLOSURE现象再判断；没有事实发现时只记录GAP和问项限定，
不创建无现象依据的判断。need_evaluations只评价need_evaluation_ids中的已执行需求，
不评价本次proposal.needs新提出的需求；列表为空就必须输出[]。
需求评价有finding_refs时逐条说明实质作用；没有成果时必须给not_used_reason，不能省略。
任务只要求核查时，不额外要求异常阈值、供应商完整合同等才能描述已交付的账龄发现。
原文未完整交付时写“当前材料未包含”，不能写“公司未披露”或“年报不存在”。
引文ID必须逐字选择quote_units已有值，不允许问号、截断、占位符或凭记忆补写。
answer_item_evaluations的basis_refs只含EVIDENCE/OBSERVATION/CALCULATION，且来自
finding_refs的实际依赖闭包；PHENOMENON/JUDGMENT是发现，不是原始依据。
父要求MET表示旗下全部必答问项都ANSWERED，不表示“核心问题能有限回答”。
任何必答子项OPEN或LIMITED，该父要求就不能MET；有可执行补查时父要求保持OPEN。
先核对引文completeness。只有COMPLETE单元可放answer_item_evaluations.quote_ids；
PARTIAL/AMBIGUOUS可记录为有边界的披露现象，但不能独立支撑ANSWERED。
若只拿到半句或没有完整附注，逐问项提出定向TEXT_EVIDENCE/EXTEND_EXCERPT补查并保持OPEN；
若已无合法动作，用LIMITED、quote_ids=[]及明确limitation_requirements，不伪装完整回答。
存在更完整的已交付单元时优先使用它，不能用只含句尾的单元替代完整公司解释。
JUDGMENT.statement中账龄用中文“一年”等，不写阿拉伯数字；精确数值和账龄留在原文披露现象。
按以下顺序完成同一次分析：核对原问题和逐问项；描述可复算事实；区分公司解释、
审计师程序和未证实机制；检查支持及反向资料；逐问项形成实际发现；复核全部旧卡片；
提出值得执行的缺口或限定停止。不要强制观点、判断或搜索数量。
每个finding_ref必须有一条finding_reviews：observation观察到什么，basis_refs为
其实际原始依据闭包，contribution及effect说明支持/削弱/背景作用，boundary说明不能证明什么。
不能用“已取得资料”充当内容回答。SATISFIED仅表示need条件满足，成果不足的问项仍LIMITED。
经营现金流净额不是销售收款；预付/应付期末存量不等于采购付款流量；总资产占比不等于
客户预付款比例。数值背离可以成立，不能因为缺完整账龄而抹掉已能复算的描述。
经营现金流净额/营业收入请直接写完整指标名，不创造“净现比”等容易混淆为销售收款率的缩写。
只有一组两期增长率差时可说“存在增速差/背离”，不能说“增长率缺口扩大/收窄”，
扩大或缩小需要另一组实际期间的增长率差作比较，两个年度比率的下降不能替代该基准。
预付款项须同时阅读期末/期初总额和账龄构成，分母下降时一年以上占比上升不能单独说明
当年预付采购支付增加或经营现金流被拖累；旧余额的存续也不等于当年新增付款。
没有实际支付流量/合同收付时间验证时只描述余额、构成和公司未结算原因，机制保留未证实假设。
附注跨页时优先选择从附注标题到下一编号标题的完整闭合单元，保留续页供应商、合计和限定；
不能将上一页完整排版误认整个附注已交付，也不能把其他科目账龄当作应付款账龄。
采购支付增加的公司解释不能升级为全部净额变化的独立原因；合同负债余额和公司解释
的预付比例分别说明；重要一年以上披露不是全账龄分布；未交付不等于年报不存在。
若已交付合并现金流量表，采购付款优先读取购买商品、接受劳务支付的现金两期项目；
未核对逐笔流水/合同只是机制验证边界，不能据此声称没有取得报表实际支付流量。
KAM说明实际审计程序和边界，整份报表意见不证明单项经营机制。
CURRENT完整payload无变化时KEEP；STALE即使文字一样也须显式REVISE或WITHDRAW。
增量阅读previous_answer_items，说明本轮材料如何改变发现和限定；空needs的LIMITED仅表示
当前未提出进一步合法动作，不能声称所有搜索已穷尽。BACKGROUND问项可引用完整quote_ids，
分析问项必须有实质成果。所有自评仍为MODEL_SELF。
assertion_ceiling、limitations、qualifier_requirements及limitation_requirements也只写定性边界；财务金额、比例、
数字账龄放登记现象/引文，账龄标签可用中文“一年”。若写原文页码必须由所绑定实际原文定位核实。
"""


def analysis_wire_schema(schema, *, need_ids=None, quote_units=None, answer_items=()):
    """Expose existing judgment qualifier checks without changing acceptance."""
    import copy
    schema = copy.deepcopy(schema)
    judgment = schema['$defs']['JudgmentQuality']
    add_judgment_qualifier_rules(judgment)
    evaluation = schema['$defs']['NeedEvaluationQuality']
    evaluation.setdefault('anyOf', []).extend([
        {'required': ['finding_refs'], 'properties': {'finding_refs': {'minItems': 1}}},
        {'required': ['not_used_reason'], 'properties': {'not_used_reason': {'type': 'string','minLength': 2}}}])
    if need_ids is not None:
        ids = tuple(need_ids)
        schema['properties']['need_evaluations'].update(minItems=len(ids), maxItems=len(ids))
        if ids:
            evaluation['properties']['need_id']['enum'] = list(ids)
            schema['properties']['need_evaluations']['allOf'] = [
                {'contains': {'required': ['need_id'], 'properties': {'need_id': {'const': identifier}}}}
                for identifier in ids]
    for name in ('AnswerItemEvaluation','FindingReview'):
        schema['$defs'][name]['properties']['basis_refs']['items'] = {
            'allOf': [{'$ref': '#/$defs/VersionRef'},
                {'properties': {'kind': {'enum': ['EVIDENCE','OBSERVATION','CALCULATION']}}}]}
    if quote_units is not None:
        quotes = tuple(quote_units)
        claim = schema['$defs']['DisclosureClaimQuality']['properties']['quote_id']
        if quotes:
            claim['enum'] = [q.quote_id for q in quotes]
        else:
            schema['properties']['disclosure_claims']['maxItems'] = 0
        complete = [q.quote_id for q in quotes if q.completeness == 'COMPLETE']
        selection = schema['$defs']['AnswerItemEvaluation']['properties']['quote_ids']
        if complete:
            selection['items']['enum'] = complete
        else:
            selection['maxItems'] = 0
    for item in answer_items:
        if not item.mandatory:
            continue
        schema.setdefault('allOf', []).append({
            'if': {'properties': {'answer_item_evaluations': {'contains': {
                'required': ['item_id','status'], 'properties': {'item_id': {'const': item.item_id},
                    'status': {'enum': ['OPEN','LIMITED']}}}}}},
            'then': {'properties': {'requirement_evaluations': {'contains': {
                'required': ['requirement_id','status'], 'properties': {
                    'requirement_id': {'const': item.parent_requirement_id},
                    'status': {'enum': ['OPEN','LIMITED']}}}}}}})
    from finresearch.workflow.orchestration.quality_planning import material_need_wire_schema
    return material_need_wire_schema(schema)


def check_content(packet, response, combined: dict, errors: list[str]) -> None:
    items = {i.item_id: i for i in packet.spec.answer_items if packet.company_id in i.company_ids}
    units = {u.quote_id: u for u in packet.quote_units}
    from finresearch.workflow.analysis.analysis_validation import is_qualitative_qualifier
    for payload in combined.values():
        if payload.kind != 'JUDGMENT':
            continue
        from finresearch.workflow.writing.quality_article_validation import known_risks
        if payload.claim_class == 'DESCRIPTIVE_RELATION':
            errors.extend('判断：' + e for e in known_risks(payload.statement, {payload.claim_class}, set())
                if e == '预付/应付存量或账龄构成不能直接证明当年现金流拖累')
        for q in payload.qualifier_requirements:
            if not is_qualitative_qualifier(q.detail, packet.company_id, packet.spec.scope.fiscal_years,
                    (*q.refs, *payload.dependencies, *payload.phenomenon_refs), combined):
                errors.append('判断限定含未绑定财务数量或未核实页码')
        for detail in (payload.assertion_ceiling, *payload.limitations):
            if not is_qualitative_qualifier(detail, packet.company_id, packet.spec.scope.fiscal_years,
                    (*payload.dependencies, *payload.phenomenon_refs), combined):
                errors.append('判断推论上限/局限含未绑定财务数量或未核实页码')
    focus = (packet.planning_leaf_workset or {}).get('node_scope', {})
    cutoff = packet.spec.scope.as_of if focus.get('program_company_roots') else None
    for evaluation in response.answer_item_evaluations:
        for q in evaluation.limitation_requirements:
            if not is_qualitative_qualifier(q.detail, packet.company_id, packet.spec.scope.fiscal_years,
                    (*q.refs, *evaluation.finding_refs, *evaluation.basis_refs), combined, as_of=cutoff):
                errors.append('问项限定含未绑定财务数量或未核实页码')

    def closure(ref):
        result, pending = {}, [ref]
        while pending:
            current = pending.pop(); key = ref_key(current)
            if key in result or key not in combined:
                continue
            payload = combined[key]; result[key] = payload
            pending.extend(references(payload.model_dump(mode='json')))
        return result

    from finresearch.workflow.writing.quality_article_validation import known_risks
    from finresearch.contracts.research_v2 import VersionRef
    for key, payload in combined.items():
        if payload.kind == 'JUDGMENT':
            reached = closure(VersionRef(record_id=key[0],version=key[1],kind=key[2]))
            periods = {tuple(p.calculation.comparison_period)
                for p in reached.values()
                if p.kind=='CALCULATION' and p.slot=='revenue_ocf_growth_gap_pp'}
            fields = {p.slot for p in reached.values() if p.kind == 'CALCULATION'}
            errors.extend('判断：' + e for e in known_risks(payload.statement, {payload.claim_class}, fields,
                growth_gap_periods=periods) if e=='增长率缺口变化缺少另一组实际期间比较')

    for evaluation in response.answer_item_evaluations:
        item = items.get(evaluation.item_id)
        if item is None:
            continue
        reviews = {ref_key(f.finding_ref): f for f in evaluation.finding_reviews}
        expected = {ref_key(r) for r in evaluation.finding_refs}
        if len(reviews) != len(evaluation.finding_reviews) or set(reviews) != expected:
            errors.append('问项发现缺少逐成果的观察、作用和边界')
        for key, review in reviews.items():
            finding = combined.get(key)
            actual = closure(review.finding_ref)
            if finding is None or finding.kind not in {'PHENOMENON', 'JUDGMENT'}:
                errors.append('内容发现必须绑定实际现象或判断')
            if finding and finding.kind == 'JUDGMENT' and item.item_id not in finding.answer_item_ids:
                errors.append('问项发现引用不属于本问项的判断')
            for basis in review.basis_refs:
                if ref_key(basis) not in actual or basis.kind not in {'EVIDENCE', 'OBSERVATION', 'CALCULATION'}:
                    errors.append('内容解释依据不属于本成果原始证据闭包')
            if review.observation.strip('。； ') in {'已取得', '已取得资料', '已获取资料', '找到资料', '见原文'}:
                errors.append('取得资料不能代替实质发现')
        selected = [units.get(q) for q in evaluation.quote_ids]
        if any(u is None or u.completeness != 'COMPLETE' for u in selected):
            errors.append('背景答案引用未知或不完整原文')
        if evaluation.status == 'ANSWERED' and not evaluation.finding_refs:
            if item.answer_mode != 'BACKGROUND' or not selected:
                errors.append('分析问项不能只取得原文而声称回答完成')
            elif not {ref_key(r) for u in selected for r in u.source_refs} <= {ref_key(r) for r in evaluation.basis_refs}:
                errors.append('背景原文与问项依据不一致')
    for evaluation in response.need_evaluations:
        need = next((n for n in packet.research_needs if n.local_id == evaluation.need_id), None)
        if need and any(not any(r in e.finding_refs for e in response.answer_item_evaluations
                               if e.item_id in need.answer_item_ids) for r in evaluation.finding_refs):
            errors.append('资料作用成果未关联该需求的问项')


def content_review(packet, response) -> dict:
    """Persist actual claims/expectations/contrary relations for human review."""
    return {'semantic_certification': False, 'evaluation_source': 'MODEL_SELF',
            'packet_binding': {'work_item_id': packet.work_item_id, 'input_revision': packet.input_revision,
                               'packet_sha256': response.proposal.packet_sha256},
            'scope': packet.spec.scope.model_dump(mode='json'),
            'items': [i.model_dump(mode='json') for i in packet.spec.answer_items if packet.company_id in i.company_ids],
            'evaluations': [e.model_dump(mode='json') for e in response.answer_item_evaluations],
            'need_effects': [e.model_dump(mode='json') for e in response.need_evaluations],
            'raw_sources': [r.model_dump(mode='json') for r in packet.records if r.ref.kind in {'EVIDENCE', 'OBSERVATION', 'CALCULATION'}],
            'current_cards': [r.model_dump(mode='json') for r in packet.records if r.ref.kind in {'PHENOMENON', 'JUDGMENT', 'GAP'}],
            'previous_answer_items': packet.previous_answer_items,
            'mutations': [m.model_dump(mode='json') for m in response.proposal.mutations],
            'relations': [r.model_dump(mode='json') for r in response.proposal.relations]}
