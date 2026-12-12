"""U5 mechanical guards, deliberately distinct from independent semantic review."""
from decimal import Decimal, ROUND_HALF_UP
import re
from finresearch.contracts.metrics import CALCULATION_FORMATS, stable_sha256
from finresearch.storage.research_store_v2 import references
from finresearch.workflow.projection.analysis_packets import ref_key, owner
from finresearch.workflow.writing.final_packets import number_label, SAFE_TRANSITIONS


def format_number(number, record):
    """Validate exact company/year/unit/status; render CNY yuan or percent.

    Growth anchors its end year; the record still carries both comparison years.
    No new math except display conversion and documented decimal rounding.
    """
    p = record.payload
    if p.kind == 'OBSERVATION':
        o = p.observation
        if (o.company_id,o.fiscal_year,o.value_status,o.standard_unit,number.format) != (number.company_id,number.fiscal_year,'OBSERVED','CNY_YUAN','AMOUNT_CNY'):
            raise ValueError('金额公司/年份/单位/状态错误')
        value, unit = o.standard_value, '元'
    elif p.kind == 'CALCULATION':
        c = p.calculation
        expected = CALCULATION_FORMATS[c.output_unit]
        if c.company_id != number.company_id or c.comparison_period[-1] != number.fiscal_year or c.status != 'VALID' or number.format != expected:
            raise ValueError('计算公司/期间/格式/状态错误')
        value = c.value * 100 if expected == 'RATIO_PERCENT' else c.value
        unit = {'RATIO_PERCENT': '%', 'PERCENTAGE_POINT': '个百分点', 'AMOUNT_CNY': '元'}[expected]
    else:
        raise ValueError('数字来源类型错误')
    if value is None or not value.is_finite():
        raise ValueError('数字值缺失/非有限')
    return format_decimal(value, unit, number.decimal_places)


def format_decimal(value, unit, decimal_places):
    """Shared display rule; callers retain their own source/type validation."""
    rounded = value.quantize(Decimal(1).scaleb(-decimal_places), rounding=ROUND_HALF_UP)
    if rounded == 0:
        rounded = abs(rounded)  # Never display misleading negative zero.
    return f'{rounded:,.{decimal_places}f}'+unit


def validate_article(prepared, draft):
    from finresearch.workflow.writing.context_writer_repair_ingress import PreparedWriterRepair, validate as validate_repair
    if type(prepared) is PreparedWriterRepair:
        return validate_repair(prepared, draft)
    from finresearch.workflow.writing.context_writer import PreparedContextArticle, validate as validate_context
    if type(prepared) is PreparedContextArticle:
        return validate_context(prepared, draft)
    from finresearch.contracts.execution import artifact_capabilities
    if artifact_capabilities(prepared.packet, 'WRITER').quality:
        from finresearch.workflow.writing.quality_article_validation import validate
        return validate(prepared, draft)
    packet, identity = prepared.packet, prepared.identity
    errors, review = [], []
    effective = {ref_key(r.ref):r for r in packet.effective_records}
    whitelist = {ref_key(r) for r in packet.citation_whitelist}
    notices = {n.notice_id:n for n in packet.required_notices}
    notice_seen = set()
    paragraph_companies, paragraph_refs = {}, {}
    if draft.final_revision != packet.final_revision or draft.final_packet_sha256 != identity.packet_sha256:
        errors.append('草稿未绑定冻结资料包/revision')
    banned = re.compile(r'买入|卖出|推荐购买|投资建议|目标价|稳赚|必然|最优|最好|最差|排名|主要导致|证明原因|因此导致|驱动增长')
    for paragraph in draft.paragraphs:
        companies, used = set(), set()
        if paragraph.optional_heading and (banned.search(paragraph.optional_heading) or re.search(r'\d',paragraph.optional_heading)):
            errors.append('标题含未绑定数值/断言')
        for index, span in enumerate(paragraph.spans):
            place = f'{paragraph.paragraph_id}/{index}'
            refs = (*span.citation_refs,*span.judgment_refs)
            for ref in refs:
                key = ref_key(ref)
                if key not in effective or ref in span.citation_refs and key not in whitelist:
                    errors.append(place+'：未知/失效/撤回引用')
                else:
                    r = effective[key]
                    company = owner(r)
                    if company:
                        companies.add(company)
                    elif r.ref.kind == 'COMPARISON':
                        companies.update(r.payload.companies)
                    if span.assertion_kind in {'FACT','DISCLOSURE','INFERENCE'}:
                        used.add(key)
            if span.number_ref:
                key = ref_key(span.number_ref.record_ref)
                if span.assertion_kind != 'FACT' or key not in whitelist or span.number_ref.record_ref not in span.citation_refs:
                    errors.append(place+'：数字槽未绑定有效事实引用')
                elif any(owner(effective[ref_key(r)]) not in {None,span.number_ref.company_id} for r in refs if ref_key(r) in effective):
                    errors.append(place+'：数字片段串公司')
                else:
                    try:
                        format_number(span.number_ref,effective[key])
                        previous = paragraph.spans[index-1] if index else None
                        if previous is None or previous.assertion_kind!='FACT' or previous.text!=number_label(effective[key]) or previous.citation_refs!=(span.number_ref.record_ref,):
                            errors.append(place+'：数字必须紧随同记录的公司/期间/指标标签')
                    except ValueError as exc:
                        errors.append(place+'：'+str(exc))
                if span.notice_id or span.judgment_refs:
                    errors.append(place+'：数字不得冒充推论/限定')
                continue
            text = span.text
            if span.notice_id:
                notice = notices.get(span.notice_id)
                if span.assertion_kind != 'LIMITATION' or not notice or text != notice.text or span.citation_refs != notice.citation_refs or span.judgment_refs:
                    errors.append(place+'：限定内容/绑定被改写')
                else:
                    notice_seen.add(span.notice_id)
                continue
            if banned.search(text):
                errors.append(place+'：不允许新因果/排名/交易建议')
            if span.assertion_kind == 'INFERENCE':
                if len(span.judgment_refs)!=1 or ref_key(span.judgment_refs[0]) not in effective:
                    errors.append(place+'：推论缺少唯一当前判断')
                else:
                    r = effective[ref_key(span.judgment_refs[0])]
                    if text != r.payload.statement or not span.citation_refs:
                        errors.append(place+'：推论超出已核验判断原句或缺少依据')
                    allowed = {ref_key(rel.source_ref) for rel in packet.relations if rel.judgment_ref==r.ref and rel.relation!='IRRELEVANT'}
                    # Traverse typed dependencies too, not any legal ID from another card.
                    todo = list(references(r.payload.model_dump(mode='json')))
                    visited = set()
                    while todo:
                        ref = todo.pop(); key = ref_key(ref)
                        if key in visited:
                            continue
                        visited.add(key)
                        if key in whitelist:
                            allowed.add(key)
                        if key in effective:
                            todo.extend(references(effective[key].payload.model_dump(mode='json')))
                    if any(ref_key(c) not in allowed for c in span.citation_refs):
                        errors.append(place+'：合法ID不能替代该判断的真实依据')
                    review.append({'location':place,'text':text,'judgment':r.model_dump(mode='json'),'assertion_ceiling':r.payload.assertion_ceiling})
            elif span.judgment_refs:
                errors.append(place+'：非推论不得隐藏判断绑定')
            if span.assertion_kind == 'DISCLOSURE':
                quoted = text.removeprefix('公司披露：')
                sources = [effective[ref_key(c)] for c in span.citation_refs if ref_key(c) in effective and c.kind=='EVIDENCE']
                if not text.startswith('公司披露：') or not quoted.strip() or len(sources)!=1 or len(span.citation_refs)!=1 or not any(quoted in l.text for l in sources[0].payload.locators):
                    errors.append(place+'：披露未保持公司归属/精确连续原句')
                else:
                    review.append({'location':place,'text':text,'source':sources[0].model_dump(mode='json'),'interpretation':'COMPANY_DISCLOSURE_NOT_CAUSAL_PROOF'})
            elif span.assertion_kind == 'FACT':
                labels = {number_label(effective[ref_key(c)]) for c in span.citation_refs if ref_key(c) in effective and c.kind in {'OBSERVATION','CALCULATION'}}
                comparisons = {effective[ref_key(c)].payload.statement for c in span.citation_refs if ref_key(c) in effective and c.kind=='COMPARISON'}
                if text not in labels | comparisons:
                    errors.append(place+'：事实文字不属于已登记数值标签/程序比较')
            elif span.assertion_kind in {'TRANSITION','LIMITATION'}:
                if text not in SAFE_TRANSITIONS and re.search(r'\d|[一二三四五六七八九十百千万亿]+(?:元|%|个百分点)|增长|下降|增加|减少|优于|高于|低于|导致|因为|由于|原因是|证明|收益率',text):
                    errors.append(place+'：自由组织文字含未锚定数字/事实/原因')
                review.append({'location':place,'text':text,'independent_semantic_review_required':True})
        paragraph_companies[paragraph.paragraph_id] = companies
        paragraph_refs[paragraph.paragraph_id] = used
    if notice_seen != set(notices):
        errors.append('遗漏重要反证/缺口/限定/停止说明')
    expected = {(c.company_id,c.requirement_id):c for c in packet.answer_coverage}
    actual = [(c.company_id,c.requirement_id) for c in draft.coverage]
    if len(actual)!=len(set(actual)) or set(actual)!=set(expected):
        errors.append('公司×回答项覆盖不完整/重复/越界')
    for coverage in draft.coverage:
        row = expected.get((coverage.company_id,coverage.requirement_id))
        if row is None:
            continue
        companies = set().union(*(paragraph_companies[p] for p in coverage.paragraph_ids))
        used = set().union(*(paragraph_refs[p] for p in coverage.paragraph_ids))
        if row.status=='MET' and (coverage.company_id not in companies or not used.intersection(ref_key(r) for r in row.basis_refs)):
            errors.append('MET回答项缺少该公司实际依据')
        if row.status!='MET' and not any(s.notice_id and s.text.startswith(f'{row.company_id} 回答项{row.requirement_id}仍为') for p in draft.paragraphs if p.paragraph_id in coverage.paragraph_ids for s in p.spans):
            errors.append('未完成回答项覆盖未落到对应限定段落')
    return {'accepted':not errors,'errors':errors,'semantic_review':'NOT_INDEPENDENTLY_VERIFIED',
        'review_samples':review,'final_packet_sha256':identity.packet_sha256,'article_sha256':stable_sha256(draft.model_dump(mode='json'))}
