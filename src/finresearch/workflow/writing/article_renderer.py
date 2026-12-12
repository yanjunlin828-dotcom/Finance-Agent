"""U5b one deterministic citation map for Markdown and future web/export."""
import re
from finresearch.contracts.article_v2 import CitationTarget
from finresearch.storage.research_store_v2 import references
from finresearch.workflow.projection.analysis_packets import ref_key
from finresearch.workflow.writing.article_validation import format_number


def escape_markdown(text):
    # The model supplies prose, never markup/URLs. Prevent headings, footnotes,
    # tables, code and link syntax from changing attribution during rendering.
    text = text.replace('&','&amp;').replace('<','&lt;').replace('>','&gt;')
    return re.sub(r'([\\`*_{}\[\]()#+.!|~\-])',r'\\\1',text).replace('\n',' ')


def render_article(packet, draft):
    from finresearch.contracts.execution import artifact_capabilities
    if artifact_capabilities(packet, 'WRITER').quality:
        from finresearch.workflow.writing.quality_renderer import render_quality_article
        return render_quality_article(packet, draft)
    records = {ref_key(r.ref):r for r in packet.effective_records}
    targets, order, span_map = {}, [], []
    def expand(ref, trail=()):
        key = ref_key(ref)
        if key in trail:
            raise ValueError('引用依赖环')
        record = records.get(key)
        if record is None:
            raise ValueError('引用依赖不是最终有效版本')
        target = None
        if ref.kind=='EVIDENCE':
            target = CitationTarget(ref=ref,locators=record.payload.locators)
        elif ref.kind=='CALCULATION':
            target = CitationTarget(ref=ref,calculation_input_refs=record.payload.dependencies,formula_id=record.payload.calculation.formula_id)
        if target:
            if key not in targets:
                targets[key] = target
                order.append(key)
            own = [key]
        else:
            own = []
        deps = record.payload.dependencies if ref.kind in {'OBSERVATION','CALCULATION','COMPARISON'} else ()
        for dep in deps:
            own.extend(expand(dep,trail+(key,)))
        if not own:
            raise ValueError('引用无法到达原文/计算')
        return list(dict.fromkeys(own))
    body = []
    for paragraph in draft.paragraphs:
        if paragraph.optional_heading:
            body.append('## '+escape_markdown(paragraph.optional_heading))
        parts=[]
        for i, span in enumerate(paragraph.spans):
            value = format_number(span.number_ref,records[ref_key(span.number_ref.record_ref)]) if span.number_ref else span.text
            keys=[]
            for ref in span.citation_refs:
                keys.extend(expand(ref))
            keys=list(dict.fromkeys(keys))
            numbers=[order.index(k)+1 for k in keys]
            parts.append(escape_markdown(value)+''.join(f'[^ref-{n}]' for n in numbers))
            span_map.append({'paragraph_id':paragraph.paragraph_id,'span_index':i,'text':value,
                'citation_numbers':numbers,'citation_refs':[r.model_dump(mode='json') for r in span.citation_refs],
                'judgment_refs':[r.model_dump(mode='json') for r in span.judgment_refs],
                'number_ref':span.number_ref.model_dump(mode='json') if span.number_ref else None,'notice_id':span.notice_id})
        body.append(''.join(parts))
    entries=[]
    for n,key in enumerate(order,1):
        target=targets[key]; record=records[key]
        entries.append({'number':n,'target':target.model_dump(mode='json'),'record':record.model_dump(mode='json')})
        if target.ref.kind=='EVIDENCE':
            description='；'.join(f'{l.document_id}，PDF物理页{l.pdf_page}，行{l.line_start}—{l.line_end}，原文：{l.text}' for l in target.locators)
        else:
            c=record.payload.calculation
            description=f'计算 {record.payload.slot}，公式 {c.formula_id}（{c.expression}），公司 {c.company_id}，期间 {c.comparison_period}，状态 {c.status}。输入定位见同片段原文引用。'
        body.append(f'[^ref-{n}]: '+escape_markdown(description))
    mapping={'schema_version':2,'contract_revision':'u5_1','final_revision':packet.final_revision,
        'targets':entries,'spans':span_map,'semantic_review':'NOT_INDEPENDENTLY_VERIFIED'}
    return '\n\n'.join(body)+'\n',mapping
