"""Q3 reconstructable full quote units over immutable delivered EVIDENCE.

Ranges retain exact Unicode offsets and line breaks. Completeness is a
conservative mechanical screen, not proof of sufficient meaning. No tool/model
call occurs here; undelivered adjacent pages are never silently fetched.
"""
import hashlib
import re
from finresearch.contracts.metrics import stable_sha256
from finresearch.contracts.quality_v1 import QuoteUnit, QuoteRange, SourceSection


def issuer_prefix(issuer):
    return {'COMPANY': '公司披露：', 'AUDITOR': '审计师报告：', 'UNKNOWN': '原文摘录（主体未明确）：'}[issuer]


def register_sections(sources):
    """Register an auditor chapter only with its heading, identity and end.

    Uses already verified canonical page snapshots; no new read allowance.
    Uncertain boundaries leave auditor attribution UNKNOWN, never COMPANY.
    """
    sections = []
    for document_id, doc in sources.corpus.documents.items():
        pages = sorted((p for (d, _), p in sources.by_page.items() if d == document_id), key=lambda p: p.pdf_page)
        audit_starts = [i for i, p in enumerate(pages) if re.search(r'(?m)^\s*(?:[一二三四五六七八九十]+[、.．]?\s*)?审计报告\s*$', p.normalized_text)]
        audit = None
        uncertain = set()
        for start in audit_starts:
            identity = '\n'.join(p.normalized_text for p in pages[start:start + 2])
            if not re.search(r'我们独立于|独立注册会计师|注册会计师.*审计', identity):
                uncertain.add(pages[start].pdf_page)
                continue
            end = next((i for i in range(start + 1, min(len(pages), start + 15))
                        if re.search(r'(?m)^\s*(?:\d+[、.．]?\s*)?合并资产负债表\s*$', pages[i].normalized_text)), None)
            if end is not None:
                audit = (pages[start].pdf_page, pages[end].pdf_page - 1)
                break
            uncertain.update(p.pdf_page for p in pages[start:start + 15])
        for page in pages:
            if audit and audit[0] <= page.pdf_page <= audit[1]:
                continue
            if page.pdf_page in uncertain or re.search(r'我们独立于|我们的审计|注册会计师', page.normalized_text):
                continue
            sections.append(SourceSection(document_id=document_id, document_sha256=doc.sha256,
                page_start=page.pdf_page, page_end=page.pdf_page, issuer='COMPANY', chapter='登记年报公司正文',
                registration_basis='已核验发行人年报；排除未确定审计章节/第一人称审计页'))
        if audit:
            sections.append(SourceSection(document_id=document_id, document_sha256=doc.sha256,
                page_start=audit[0], page_end=audit[1], issuer='AUDITOR', chapter='审计报告',
                registration_basis='锁定快照的独立审计报告标题、审计主体及下一合并报表标题'))
    merged = []
    for section in sorted(sections, key=lambda s: (s.document_id, s.page_start)):
        previous = merged[-1] if merged else None
        if previous and (previous.document_id, previous.document_sha256, previous.issuer, previous.chapter) == (section.document_id, section.document_sha256, section.issuer, section.chapter) and previous.page_end + 1 == section.page_start:
            merged[-1] = previous.model_copy(update={'page_end': section.page_end})
        else:
            merged.append(section)
    return tuple(merged)


def _issuer(locators, sections):
    issuers = set()
    for loc in locators:
        matched = {s.issuer for s in sections if s.document_id == loc.document_id and s.document_sha256 == loc.document_sha256
                   and s.page_start <= loc.pdf_page <= s.page_end}
        issuers.add(next(iter(matched)) if len(matched) == 1 else 'UNKNOWN')
    return next(iter(issuers)) if len(issuers) == 1 else 'UNKNOWN'


def _table_status(text):
    period = ('2023' in text and '2024' in text) or ('本期' in text and '上期' in text) or ('期末' in text and '期初' in text)
    unit = re.search(r'单位\s*[:：]?\s*(?:元|万元|人民币)|金额\s*单位|人民币元', text)
    # A section/statement label is required in addition to periods and units.
    section = re.search(r'合并.*表|附注|(?:[一二三四五六七八九十]+|\d+)[、．.）)]\s*[\u4e00-\u9fff]{2,}', text)
    return 'COMPLETE' if period and unit and section else 'AMBIGUOUS'


def _kind(text):
    numbers = re.findall(r'(?<!\d)\d[\d,]*\.\d{2}(?!\d)', text)
    # A prose explanation can contain several amounts and rates. A bare
    # numeric cell still needs a table header, period and unit.
    if (re.match(r'^(?:主营业务)?分产品(?:收入)?变动说明[:：]', text)
            and re.search(r'20\d{2}年.+?收入为', text, re.S) and '同比' in text
            and not re.search(r'\d[\d,]*\.\d{2}(?!\d|\s*(?:亿?元|万元|[%％]))', text)):
        return 'PARAGRAPH'
    return 'TABLE_REGION' if len(numbers) >= 2 else 'PARAGRAPH' if '\n' in text else 'SENTENCE'


def make_unit(records, ranges, *, sections=(), page_line_counts=None, display_transform='IDENTITY'):
    """Construct contiguous, ordered <=2-locator spans; no skipped table rows.

    Cross-page units require adjacent physical pages and exact end/start
    boundaries in delivered locators. Joins add one recorded newline only.
    """
    ranges = tuple(QuoteRange.model_validate(r) for r in ranges)
    if not ranges or len(ranges) > 2:
        raise ValueError('引文单元只能使用一至两个实际定位')
    view = {r.ref: r for r in records if r.lifecycle == 'CURRENT' and r.payload.kind == 'EVIDENCE'}
    parts, locators = [], []
    for span in ranges:
        record = view.get(span.source_ref)
        if record is None or span.locator_index >= len(record.payload.locators):
            raise ValueError('引文引用未交付/过期/越界')
        loc = record.payload.locators[span.locator_index]
        if not 0 <= span.start < span.end <= len(loc.text):
            raise ValueError('引文字范围越界')
        if parts:
            previous = locators[-1]
            prev_range = ranges[len(parts) - 1]
            if (loc.document_id, loc.document_sha256, loc.snapshot_id) != (previous.document_id, previous.document_sha256, previous.snapshot_id):
                raise ValueError('跨定位引用必须同一冻结文档')
            if loc.pdf_page == previous.pdf_page:
                raise ValueError('同一定位的跳行/拼接须改用完整连续范围')
            if loc.pdf_page != previous.pdf_page + 1 or prev_range.end != len(previous.text) or span.start != 0 or loc.line_start != 1:
                raise ValueError('禁止省略中间页、行或重排原文')
            full_count = (page_line_counts or {}).get(f'{previous.document_id}:{previous.pdf_page}')
            if full_count is None or previous.line_end != full_count:
                raise ValueError('跨页前一定位存在未交付尾行')
        parts.append(loc.text[span.start:span.end])
        locators.append(loc)
    raw = '\n'.join(parts)
    kind = _kind(raw)
    boundary = any(span.start > 0 and loc.text[span.start - 1:span.start].isdigit() and loc.text[span.start:span.start + 1].isdigit()
                   or span.end < len(loc.text) and loc.text[span.end - 1:span.end].isdigit() and loc.text[span.end:span.end + 1].isdigit()
                   for span, loc in zip(ranges, locators))
    status = _table_status(raw) if kind == 'TABLE_REGION' else 'COMPLETE' if re.search(r'[。！？.!?]\s*$', raw) else 'PARTIAL'
    if boundary:
        status = 'PARTIAL'
    first, first_loc = ranges[0], locators[0]
    before = first_loc.text[:first.start].rstrip()
    # A wrapped suffix is not a complete standalone sentence merely because
    # it has a final full stop. Keep the larger already-delivered sentence.
    if before and not re.search(r'[。！？.!?：:]$', before) and not re.match(r'(?:[（(]\d+[）)]|\d+[、．.]|[一二三四五六七八九十]+、)', raw):
        status = 'PARTIAL'
    if re.search(r'\d[.,]\s*\n\s*\d|\d\s*\n\s*\.\d', raw):
        status = 'AMBIGUOUS'  # never silently repair a broken financial token
    data = {'source_refs': tuple(dict.fromkeys(s.source_ref for s in ranges)), 'ordered_ranges': ranges,
        'raw_quote': raw, 'raw_quote_sha256': hashlib.sha256(raw.encode('utf-8')).hexdigest(),
        'issuer': _issuer(locators, sections), 'unit_type': kind, 'completeness': status,
        'display_transform': display_transform}
    identity = 'quote-' + stable_sha256({**data, 'source_refs': [r.model_dump(mode='json') for r in data['source_refs']],
                                       'ordered_ranges': [r.model_dump(mode='json') for r in ranges]})[:32]
    return QuoteUnit(quote_id=identity, **data)


def verify_unit(unit, records, *, sections=(), page_line_counts=None):
    """Recompute raw bytes/ranges/type/completeness/identity from actual sources."""
    unit = QuoteUnit.model_validate(unit)
    actual = make_unit(records, unit.ordered_ranges, sections=sections, page_line_counts=page_line_counts, display_transform=unit.display_transform)
    if actual != unit:
        raise ValueError('引文单元原文/hash/定位/主体/完整性与程序投影不符')
    return unit


def display_quote(unit):
    return ' '.join(unit.raw_quote.split()) if unit.display_transform == 'FOLD_WHITESPACE' else unit.raw_quote


def build_units(records, *, sections=(), page_line_counts=None):
    """Select full sentences/paragraphs/table regions instead of physical lines.

    Whole table locators retain neighboring headers and qualifiers. Truncated
    source tails remain PARTIAL; no words are added to complete them.
    """
    result, chunks = {}, []
    for record in records:
        if record.lifecycle != 'CURRENT' or record.payload.kind != 'EVIDENCE':
            continue
        for index, loc in enumerate(record.payload.locators):
            if _kind(loc.text) == 'TABLE_REGION':
                spans = [(0, len(loc.text))]
            else:
                ends = [match.end() for match in re.finditer(r'[。！？](?:[”’」』])?', loc.text)]
                spans = list(zip([0, *ends], [*ends, len(loc.text)]))
            # A table-bearing page may also contain a complete management
            # explanation. Preserve its full wrapped sentence separately.
            offset = 0
            lines = loc.text.splitlines(keepends=True)
            for line in lines if _kind(loc.text) == 'TABLE_REGION' else ():
                if len(re.findall(r'[\u4e00-\u9fff]', line)) >= 12 and not re.search(r'\d[\d,]*\.\d{2}', line):
                    terminal = re.search(r'[。！？]', loc.text[offset:])
                    if terminal:
                        spans.append((offset, offset + terminal.end()))
                offset += len(line)
            for start, end in spans:
                while start < end and loc.text[start].isspace():
                    start += 1
                if end - start < 2:
                    continue
                unit = make_unit(records, ({'source_ref': record.ref, 'locator_index': index, 'start': start, 'end': end},), sections=sections)
                result[unit.quote_id] = unit
            chunks.append((record, index, loc))
    # Contiguous delivered neighboring full pages can close a partial tail or
    # add a table's headers. Do not fetch an absent page or reuse unrelated text.
    ordered = sorted(chunks, key=lambda c: (c[2].document_id, c[2].pdf_page, c[2].line_start, c[0].ref.record_id))
    # A numbered note closes at the next consecutive note heading. Preserve
    # the entire intervening region, including headers, footers and every row.
    # Only already delivered adjacent page boundaries can be joined.
    heading = re.compile(r'(?m)^\s*(\d+)[、．.]\s*([\u4e00-\u9fff]{2,})[^\n]*$')
    for record, index, loc in ordered:
        starts = list(heading.finditer(loc.text))
        for start in starts:
            following = next((m for m in starts if m.start() > start.start()
                and int(m.group(1)) == int(start.group(1)) + 1), None)
            if following:
                ranges = (QuoteRange(source_ref=record.ref, locator_index=index,
                    start=start.start(), end=following.start()),)
            else:
                if (page_line_counts or {}).get(f'{loc.document_id}:{loc.pdf_page}') != loc.line_end:
                    continue
                candidates = [(r, i, l) for r, i, l in ordered
                    if l.document_id == loc.document_id and l.document_sha256 == loc.document_sha256
                    and l.snapshot_id == loc.snapshot_id and l.pdf_page == loc.pdf_page + 1 and l.line_start == 1]
                closing = next(((r, i, l, m) for r, i, l in candidates
                    for m in heading.finditer(l.text) if int(m.group(1)) == int(start.group(1)) + 1), None)
                if closing is None or closing[3].start() == 0:
                    continue
                r, i, l, end = closing
                ranges = (QuoteRange(source_ref=record.ref, locator_index=index,
                    start=start.start(), end=len(loc.text)),
                    QuoteRange(source_ref=r.ref, locator_index=i, start=0, end=end.start()))
            unit = make_unit(records, ranges, sections=sections, page_line_counts=page_line_counts)
            if unit.completeness == 'COMPLETE':
                result[unit.quote_id] = unit
    for record, index, loc in ordered:
        tails = [u for u in result.values() if u.completeness == 'PARTIAL' and len(u.ordered_ranges) == 1
                 and u.ordered_ranges[0].source_ref == record.ref and u.ordered_ranges[0].locator_index == index
                 and u.ordered_ranges[0].end == len(loc.text)]
        if (page_line_counts or {}).get(f'{loc.document_id}:{loc.pdf_page}') != loc.line_end:
            continue
        for next_record, next_index, next_loc in ordered:
            if next_loc.document_id != loc.document_id or next_loc.pdf_page != loc.pdf_page + 1 or next_loc.line_start != 1:
                continue
            match = re.search(r'[。！？]', next_loc.text)
            for tail in tails if match else ():
                unit = make_unit(records, (*tail.ordered_ranges, QuoteRange(source_ref=next_record.ref,
                    locator_index=next_index, start=0, end=match.end())), sections=sections, page_line_counts=page_line_counts)
                result[unit.quote_id] = unit
            # Neighboring table regions retain all intervening rows; a header
            # on the first page can make the two-page region interpretable.
            if _kind(loc.text) == 'TABLE_REGION' and _kind(next_loc.text) == 'TABLE_REGION':
                unit = make_unit(records, (QuoteRange(source_ref=record.ref, locator_index=index, start=0, end=len(loc.text)),
                    QuoteRange(source_ref=next_record.ref, locator_index=next_index, start=0, end=len(next_loc.text))), sections=sections, page_line_counts=page_line_counts)
                children = [u for u in result.values() if len(u.ordered_ranges) == 1
                            and u.ordered_ranges[0].start == 0
                            and (u.ordered_ranges[0].source_ref, u.ordered_ranges[0].locator_index) in
                            {(record.ref, index), (next_record.ref, next_index)}
                            and u.unit_type == 'TABLE_REGION']
                if unit.completeness == 'COMPLETE' and any(u.completeness != 'COMPLETE' for u in children):
                    result[unit.quote_id] = unit
            break
    return tuple(result[k] for k in sorted(result))
