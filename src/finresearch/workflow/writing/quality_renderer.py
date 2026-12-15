"""Q7 deterministic display units and precise citations; never create findings.

Input: Q6 accepted frozen packet/draft. Output: readable Markdown and one map
shared by web/export. Unicode offsets refer to immutable locator text. Full
table quotes fold visually, never replace or shorten the verified raw quote.
"""
import html
import hashlib
import re
from types import SimpleNamespace
from finresearch.contracts.metrics import stable_sha256
from finresearch.storage.research_store_v2 import references
from finresearch.workflow.projection.analysis_packets import ref_key
from finresearch.workflow.writing.quality_number_format import format_quality_number
from finresearch.workflow.writing.article_renderer import escape_markdown
from finresearch.workflow.evidence.evidence_units import verify_unit, display_quote, issuer_prefix


def period_label(period):
    return str(period[0]) + '年' if len(period) == 1 else '—'.join(map(str, period)) + '年'


def render_quality_article(packet, draft):
    from finresearch.contracts.execution import artifact_capabilities
    artifact_capabilities(packet, 'WRITER')
    native = draft.authoring_mode == 'AI_PARAGRAPHS'
    records = {ref_key(r.ref): r for r in packet.effective_records}
    slots = {s.number_slot_id: s for s in packet.number_slots}
    quotes = {u.quote_id: u for u in packet.quote_units}
    qualifiers = {q.qualifier_id: q for q in packet.qualifiers}
    targets, spans, paragraphs, qualifier_map = [], [], [], []
    numbers = {}

    def region(ref, index, start, end):
        loc = records[ref_key(ref)].payload.locators[index]
        raw = loc.text[start:end]
        return {'source_ref': ref.model_dump(mode='json'), 'locator_index': index,
            'document_id': loc.document_id, 'document_sha256': loc.document_sha256,
            'snapshot_id': loc.snapshot_id, 'pdf_page': loc.pdf_page,
            'line_start': loc.line_start + loc.text[:start].count('\n'),
            'line_end': loc.line_start + loc.text[:max(start, end - 1)].count('\n'),
            'char_start': start, 'char_end': end, 'raw_text': raw,
            'raw_text_sha256': hashlib.sha256(raw.encode('utf-8')).hexdigest(),
            'full_locator': loc.model_dump(mode='json'),
            'expansion_scope': 'DELIVERED_LOCATOR_ONLY'}

    def cite(value):
        key = stable_sha256(value)
        if key not in numbers:
            numbers[key] = len(targets) + 1
            targets.append({'number': numbers[key], **value})
        return numbers[key]

    def expand(ref, trail=(), selected=None):
        key = ref_key(ref)
        if key in trail or key not in records:
            raise ValueError('引用依赖缺失或存在环')
        record = records[key]
        result = []
        if ref.kind == 'EVIDENCE' and record.payload.statement is not None:
            result.append(cite({'kind': 'STRUCTURED_FIELD', 'ref': ref.model_dump(mode='json'),
                                'statement': record.payload.statement.model_dump(mode='json')}))
        elif ref.kind == 'EVIDENCE':
            result.append(cite({'kind': 'SOURCE', 'ref': ref.model_dump(mode='json'),
                'regions': [region(ref, r['locator_index'], r['start'], r['end']) for r in selected
                    if r['source_ref'] == ref.model_dump(mode='json')] if selected and any(r['source_ref'] == ref.model_dump(mode='json') for r in selected)
                    else [region(ref, i, 0, len(loc.text)) for i, loc in enumerate(record.payload.locators)]}))
        elif ref.kind == 'CALCULATION':
            result.append(cite({'kind': 'CALCULATION', 'ref': ref.model_dump(mode='json'),
                'record': record.model_dump(mode='json'), 'period_label': period_label(record.payload.calculation.comparison_period)}))
        for dep in references(record.payload.model_dump(mode='json')):
            result.extend(expand(dep, trail + (key,), selected))
        if ref.kind == 'CALCULATION':
            targets[result[0] - 1]['input_citation_numbers'] = list(dict.fromkeys(result[1:]))
        return list(dict.fromkeys(result))

    item_ranges = packet.context_policy.get('item_citation_ranges', {})
    def adopted_ranges(refs, items):
        if not item_ranges:
            return []
        ranges = [r for ref in refs for item in items
                  for r in item_ranges.get(stable_sha256([item, ref.model_dump(mode='json')]), ())]
        return list({stable_sha256(r): r for r in ranges}.values())

    def qualifier_citations(qualifier):
        refs = (*qualifier.requirement.refs, *qualifier.applies_to_refs)
        items = qualifier.item_ids or [entry.item_id for entry in packet.answer_outline
                                       if not qualifier.company_ids or entry.company_id in qualifier.company_ids]
        selected = adopted_ranges(refs, items)
        return [n for ref in refs for n in expand(ref, selected=selected)]

    def terminal(text):
        text = text.strip()
        return text if re.search(r'[。！？!?；;：:，,]$', text) else text + '。'

    def separator(left, right):
        # Segments are independent display units. Never infer a financial link.
        if not left or not right or re.search(r'[。！？!?；;：:，,\s]$', left) or re.match(r'[。！？!?；;：:，,]', right):
            return ''
        return '；'

    for paragraph in draft.paragraphs:
        units, seen_qualifiers = [], {}
        for index, segment in enumerate(paragraph.segments):
            if segment.kind == 'PROSE':
                last = 0
                for clause_index, clause in enumerate(sorted(segment.clauses, key=lambda c: c.start)):
                    text = segment.text[last:clause.end]
                    last = clause.end
                    refs = list(dict.fromkeys((*clause.basis_refs, *clause.claim_refs)))
                    selected = adopted_ranges(clause.claim_refs, clause.item_ids) or [
                        r for claim in clause.claim_refs for r in packet.context_policy.get('citation_ranges', {}).get(
                            stable_sha256(claim.model_dump(mode='json')), ())]
                    cites = list(dict.fromkeys(n for ref in refs for n in expand(ref, selected=selected)))
                    unit = {'kind': 'PROSE', 'text': text, 'segment_indices': [index],
                        'clause_index': clause_index, 'source_span': [clause.start, clause.end],
                        'claim_refs': [r.model_dump(mode='json') for r in clause.claim_refs],
                        'basis_refs': [r.model_dump(mode='json') for r in clause.basis_refs],
                        'item_ids': list(clause.item_ids), 'qualifier_ids': list(clause.qualifier_ids),
                        'citation_numbers': cites}
                    if native:
                        unit['source_spans'] = [{'segment_index': index, 'clause_index': clause_index,
                            'start': clause.start, 'end': clause.end}]
                    previous = units[-1] if units else None
                    if native and previous and previous['kind'] == 'PROSE' and previous['segment_indices'][-1] in {index, index - 1} and all(
                            previous[field] == unit[field] for field in ('claim_refs', 'basis_refs', 'item_ids', 'qualifier_ids')):
                        previous['text'] += text
                        previous['segment_indices'] = list(dict.fromkeys((*previous['segment_indices'], index)))
                        previous['source_spans'].extend(unit['source_spans'])
                        previous['citation_numbers'] = list(dict.fromkeys((*previous['citation_numbers'], *cites)))
                    else:
                        units.append(unit)
                if units and last < len(segment.text):
                    units[-1]['text'] += segment.text[last:]
            elif segment.kind == 'NUMBER':
                slot = slots[segment.number_slot_id]
                text = format_quality_number(SimpleNamespace(record_ref=slot.record_ref, company_id=segment.company_id,
                    fiscal_year=segment.fiscal_year, format=segment.format, decimal_places=segment.decimal_places),
                    records[ref_key(slot.record_ref)], packet, slot)
                number = {'segment_index': index, 'number_slot_id': slot.number_slot_id,
                    'record_ref': slot.record_ref.model_dump(mode='json'), 'period_label': period_label(slot.period),
                    'company_id': slot.company_id, 'text': text}
                amount = packet.context_policy.get('derived_amounts', {}).get(slot.number_slot_id)
                if amount is not None:
                    binding = amount['binding']; source = binding['source_range']
                    cites = [cite({'kind':'SOURCE', 'ref':slot.record_ref.model_dump(mode='json'),
                        'regions':[region(slot.record_ref, source['locator_index'], source['start'], source['end'])]})]
                    number.update(source_kind=binding['source_kind'], binding_id=binding['binding_id'],
                        acceptance_sha256=amount['acceptance_sha256'], source_range=source)
                else:
                    cites = expand(slot.record_ref, selected=adopted_ranges(segment.claim_refs, segment.item_ids))
                # Complete a same-claim natural numeric sentence with one citation
                # group after the value, rather than citing its label separately.
                if units and units[-1]['kind'] == 'PROSE' and units[-1]['segment_indices'][-1] == index - 1 and units[-1]['claim_refs'] == [r.model_dump(mode='json') for r in segment.claim_refs] and set(units[-1]['item_ids']) == set(segment.item_ids):
                    unit = units[-1]
                    if not native and re.search(r'[。！？!?；;]$', unit['text']):
                        unit['text'] += ' '
                    unit['text'] += text
                    unit['segment_indices'].append(index)
                    unit.setdefault('numbers', []).append(number)
                    unit['citation_numbers'] = list(dict.fromkeys((*unit['citation_numbers'], *cites)))
                else:
                    units.append({'kind': 'NUMBER', 'text': period_label(slot.period) + '：' + text,
                        'segment_indices': [index], 'numbers': [number], 'item_ids': list(segment.item_ids),
                        'claim_refs': [r.model_dump(mode='json') for r in segment.claim_refs], 'citation_numbers': cites})
            elif segment.kind == 'QUOTE':
                quote = verify_unit(quotes[segment.quote_id], packet.effective_records,
                    sections=packet.source_sections, page_line_counts=packet.page_line_counts)
                if quote.completeness != 'COMPLETE':
                    raise ValueError('正文不能引用不完整原文')
                target = {'kind': 'QUOTE', 'quote_id': quote.quote_id, 'issuer': quote.issuer,
                    'raw_quote': quote.raw_quote, 'raw_quote_sha256': quote.raw_quote_sha256,
                    'regions': [region(s.source_ref, s.locator_index, s.start, s.end) for s in quote.ordered_ranges]}
                units.append({'kind': 'QUOTE', 'text': quote.raw_quote if native else issuer_prefix(quote.issuer) + display_quote(quote),
                    'quote_id': quote.quote_id, 'unit_type': quote.unit_type,
                    'segment_indices': [index], 'item_ids': list(segment.item_ids), 'citation_numbers': [cite(target)]})
            elif segment.kind == 'AUTHORED_QUALIFIER':
                actual = [qualifiers[q] for q in segment.qualifier_ids]
                unit_index = len(units)
                for q in actual:
                    qualifier_map.append({'qualifier_id': q.qualifier_id, 'paragraph_id': paragraph.paragraph_id,
                        'segment_index': index, 'unit_index': unit_index, 'displayed_as': 'AUTHORED_TEXT',
                        'original_qualifier': q.model_dump(mode='json'), 'coverage_authority': 'MODEL_DECLARED_NOT_CERTIFIED'})
                units.append({'kind': 'AUTHORED_QUALIFIER', 'text': segment.text, 'segment_indices': [index],
                    'qualifier_ids': list(segment.qualifier_ids), 'scope': segment.scope,
                    'item_ids': sorted({i for q in actual for i in q.item_ids}),
                    'company_ids': sorted({c for q in actual for c in q.company_ids}),
                    'citation_numbers': list(dict.fromkeys(n for q in actual for n in qualifier_citations(q)))})
            elif segment.kind == 'QUALIFIER':
                q = qualifiers[segment.qualifier_id]
                def placement(unit_index, displayed_as):
                    qualifier_map.append({'qualifier_id': q.qualifier_id, 'paragraph_id': paragraph.paragraph_id,
                        'segment_index': index, 'unit_index': unit_index, 'displayed_as': displayed_as,
                        'original_qualifier': q.model_dump(mode='json')})
                # Q6 already binds this exact qualifier to this exact clause.
                # Reuse its visible text only when byte-for-byte (apart from
                # whitespace) identical, retaining every original ID/scope.
                matching = next((i for i, u in enumerate(units) if u['kind'] == 'PROSE'
                    and q.qualifier_id in u.get('qualifier_ids', [])
                    and ' '.join(u['text'].split()) == ' '.join(q.requirement.detail.split())), None)
                if matching is not None:
                    placement(matching, 'BOUND_PROSE')
                    continue
                # Adjacent identical text can share a visible qualifier while
                # preserving each original scope, reason, ID and citation below.
                # Never merge across a claim or guess semantic synonyms.
                key = stable_sha256({'detail': ' '.join(q.requirement.detail.split()),
                    'companies': sorted(q.company_ids), 'items': sorted(q.item_ids)})
                previous = seen_qualifiers.get(key)
                between = units[previous + 1:] if previous is not None else ()
                adjacent = not any(u['kind'] in {'PROSE','NUMBER','QUOTE'} for u in between)
                same_bound = previous is not None and q.qualifier_id in units[previous]['qualifier_ids'] and all(
                    u['kind'] not in {'PROSE','NUMBER','QUOTE'} or u['kind']=='PROSE'
                    and q.qualifier_id in u.get('qualifier_ids',[]) for u in between)
                if previous is not None and (adjacent or same_bound):
                    unit = units[seen_qualifiers[key]]
                    unit['qualifier_ids'].append(q.qualifier_id)
                    unit['segment_indices'].append(index)
                    unit['item_ids'] = sorted(set(unit['item_ids']) | set(q.item_ids))
                    unit['citation_numbers'] = list(dict.fromkeys((*unit['citation_numbers'],
                        *(n for r in q.requirement.refs for n in expand(r)))))
                    placement(seen_qualifiers[key], unit['qualifier_ids'][0])
                    continue
                seen_qualifiers[key] = len(units)
                placement(len(units), q.qualifier_id)
                units.append({'kind': 'QUALIFIER', 'text': q.requirement.detail, 'segment_indices': [index],
                    'qualifier_ids': [q.qualifier_id], 'item_ids': list(q.item_ids), 'company_ids': list(q.company_ids),
                    'citation_numbers': list(dict.fromkeys(n for r in q.requirement.refs for n in expand(r)))})
            else:
                units.append({'kind': 'CONNECTIVE', 'text': segment.text + '：', 'segment_indices': [index], 'citation_numbers': []})
        # Keep every original qualifier occurrence and binding, sharing only
        # identical visible text within this paragraph. Scope identities remain
        # distinct in the map; each bound prose unit links its own exact rows.
        compact, old_to_new, by_detail = [], {}, {}
        for old_index, unit in enumerate(units):
            key = ' '.join(unit['text'].split()) if unit['kind'] == 'QUALIFIER' else None
            if key is not None and key in by_detail:
                new_index = by_detail[key]
                existing = compact[new_index]
                for field in ('qualifier_ids', 'segment_indices'):
                    existing[field].extend(unit[field])
                for field in ('item_ids', 'company_ids', 'citation_numbers'):
                    existing[field] = list(dict.fromkeys((*existing[field], *unit[field])))
            else:
                new_index = len(compact)
                compact.append(unit)
                if key is not None:
                    by_detail[key] = new_index
            old_to_new[old_index] = new_index
        order = list(range(len(compact))) if native else [i for i, u in enumerate(compact) if u['kind'] != 'QUALIFIER'] + [
            i for i, u in enumerate(compact) if u['kind'] == 'QUALIFIER']
        reordered = {old: new for new, old in enumerate(order)}
        units = [compact[i] for i in order]
        boundary_id = 'boundary-' + stable_sha256(paragraph.paragraph_id)[:16]
        boundary_indices = [i for i, u in enumerate(units) if u['kind'] == 'QUALIFIER']
        boundary_rows = {i: n for n, i in enumerate(boundary_indices, 1)}
        fold_boundaries = any(u['kind'] != 'QUALIFIER' for u in units) or any(
            qualifiers[q].applies_to_refs or qualifiers[q].item_ids
            for i in boundary_indices for q in units[i]['qualifier_ids'])
        for placement in qualifier_map:
            if placement['paragraph_id'] == paragraph.paragraph_id:
                placement['unit_index'] = reordered[old_to_new[placement['unit_index']]]
                if placement['unit_index'] in boundary_rows:
                    placement['displayed_as'] = 'PARAGRAPH_BOUNDARY'
        rendered, plain, boundary_text = '', '', []
        for i, unit in enumerate(units):
            value = unit['text'] if native or unit['kind'] == 'CONNECTIVE' else terminal(unit['text'])
            gap = '' if native else separator(plain, value)
            unit.update(paragraph_id=paragraph.paragraph_id, unit_index=i,
                display_start=len(plain) + len(gap), display_end=len(plain) + len(gap) + len(value), text=value)
            spans.append(unit)
            displayed_citations = unit['citation_numbers']
            if (native and unit['kind'] == 'AUTHORED_QUALIFIER' and unit['scope'] == 'PARAGRAPH'
                    and displayed_citations and i > 0 and units[i-1]['kind'] == 'PROSE'
                    and set(displayed_citations) <= set(units[i-1]['citation_numbers'])):
                # Keep the complete per-unit evidence map. Only the adjacent
                # duplicate visible marks are omitted; new sources still show.
                displayed_citations = []
                unit['display_citation_numbers'] = []
                unit['citation_display_policy'] = 'ADJACENT_PROSE_ALREADY_CITES_ALL_SOURCES'
            marks = ''.join(f'[^ref-{n}]' for n in displayed_citations)
            bound_ids = set(unit.get('qualifier_ids', [])) if unit['kind'] == 'PROSE' else set()
            rows = [boundary_rows[j] for j in boundary_indices
                if bound_ids.intersection(units[j]['qualifier_ids'])]
            unit['boundary_rows'] = rows
            unit['boundary_anchor_ids'] = [boundary_id + '-' + str(n) for n in rows]
            if rows:
                title = '本句适用第' + '、'.join(map(str, rows)) + '条边界；见紧随本段的完整列表'
                marks += '<sup><a href="#' + boundary_id + '" title="' + html.escape(title, quote=True)
                marks += '">推论边界</a></sup>'
            if unit['kind'] == 'QUALIFIER' and fold_boundaries:
                n = boundary_rows[i]
                boundary_text.append('<li id="' + boundary_id + '-' + str(n) + '">'
                    + html.escape(value) + marks + '</li>')
            elif unit.get('unit_type') == 'TABLE_REGION':
                # HTML is exclusively program generated and escaped. This
                # preserves complete table headers/rows without a page-long footnote.
                rendered += '\n\n<details><summary>完整表格原文（可展开）</summary><pre>' + html.escape(value) + '</pre></details>\n\n' + marks
            else:
                rendered += gap + escape_markdown(value) + marks
            plain += gap + value
        if boundary_text:
            rendered += '\n\n<details id="' + boundary_id + '"><summary>本段证据与推论边界（'
            rendered += str(len(boundary_text)) + '条，展开查看）</summary>\n\n<ol>\n'
            rendered += '\n'.join(boundary_text) + '\n</ol>\n\n</details>'
        paragraphs.append({'paragraph_id': paragraph.paragraph_id, 'heading': paragraph.optional_heading,
            'text': plain, 'unit_indices': [s['unit_index'] for s in spans if s['paragraph_id'] == paragraph.paragraph_id]})
        paragraphs[-1]['markdown'] = ('## ' + escape_markdown(paragraph.optional_heading) + '\n\n' if paragraph.optional_heading else '') + rendered
    body = [p['markdown'] for p in paragraphs]
    for sample in packet.stop_detail.get('sample_coverage', ()):
        question = next(i.question for i in packet.spec.answer_items if i.item_id == sample['item_id'])
        body.append('**' + escape_markdown(question) + '** ' + escape_markdown(sample['detail']))
    readable = packet.context_policy.get('display_revision') == 'adopted-ranges-display-1'
    source_titles = {r.payload.locators[0].document_id: str(r.payload.fiscal_year) + '年年度报告（' + r.payload.company_id + '）'
        for r in packet.effective_records if r.payload.kind == 'EVIDENCE' and r.payload.locators}

    for target in targets:
        if target['kind'] == 'STRUCTURED_FIELD':
            statement = target['statement']
            text = (f'{statement["company_id"]} {statement["fiscal_year"]} 年合并利润表，东方财富，'
                    f'响应字段 {statement["json_pointer"]}，版本日期 {statement["version_date"]}，'
                    f'响应 SHA-256 {statement["response_sha256"]}。')
        elif target['kind'] == 'CALCULATION':
            p = records[ref_key(type(packet.effective_records[0].ref).model_validate(target['ref']))].payload
            c = p.calculation
            text = f'{c.company_id}，{target["period_label"]}，计算 {p.slot}；公式 {c.formula_id}（{c.expression}）。精确输入与原文见引用映射。'
        else:
            text = '；'.join(f'{r["document_id"]}，PDF物理页{r["pdf_page"]}，行{r["line_start"]}—{r["line_end"]}，字符[{r["char_start"]},{r["char_end"]})' for r in target['regions'])
        if readable and target['kind'] != 'CALCULATION':
            for document_id, title in source_titles.items():
                text = text.replace(document_id, title)
        body.append(f'[^ref-{target["number"]}]: ' + escape_markdown(text))
    mapping = {'schema_version': 3, 'contract_revision': 'unified_quality_1', 'final_revision': packet.final_revision,
        'targets': targets, 'spans': spans, 'paragraphs': paragraphs, 'qualifier_display_map': qualifier_map,
        'coverage': [c.model_dump(mode='json') for c in draft.coverage],
        'offset_unit': 'UNICODE_CODEPOINT_HALF_OPEN',
        'authoring_mode': draft.authoring_mode,
        'qualifier_display_policy': 'AI_AUTHORED_TEXT_UNCHANGED' if native else 'SCOPED_PARAGRAPH_ASIDE_EXACT_TEXT_ONLY',
        'semantic_review': 'NOT_INDEPENDENTLY_VERIFIED'}
    return '\n\n'.join(body) + '\n', mapping
