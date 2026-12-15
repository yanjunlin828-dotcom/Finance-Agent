"""Select actual disclosure lines within already eligible filing pages."""
import re
from dataclasses import dataclass

from finresearch.contracts.derived_amounts import parse_cny_cell


@dataclass(frozen=True)
class RevenueGroup:
    start: int
    end: int
    years: tuple[int, int]
    unit: str
    rows: dict[str, tuple[str, str]]
    offsets: dict[str, tuple[int, int]]


def revenue_group(text):
    """Two amount/share columns. Retain exact cell offsets in the unmodified source."""
    if re.search(r'(产品分类|分类口径|产品口径).{0,16}(发生变化|已调整|不可比)|上期数据不可比', text):
        return None
    lines = text.splitlines(keepends=True)
    titles = [i for i, line in enumerate(lines) if re.fullmatch(
        r'(?:[（(]?\d+[）).、]?\s*)?营业收入构成(?:表)?', line.strip())]
    groups = [i for i, line in enumerate(lines) if line.strip() in {'分产品', '分产品类别'}]
    if len(titles) != 1 or len(groups) != 1 or groups[0] <= titles[0]:
        return None
    start, group = titles[0], groups[0]
    header = ''.join(lines[start:group])
    unit = re.findall(r'(?m)^\s*单位\s*[:：]\s*(?:人民币)?(万元|元)[ \t]*$', header)
    years = re.findall(r'(?<!\d)(\d{4})年度?', header)
    if (len(unit) != 1 or len(years) != 2 or int(years[0]) != int(years[1]) + 1
            or not re.search(r'金额\s+占营业收入比重\s+金额\s+占营业收入比重', header)
            or re.search(r'外币|美元|港元|港币|欧元|USD|HKD', header)):
        return None
    totals = [i for i in range(start, group) if lines[i].strip().startswith('营业收入合计')]
    if len(totals) != 1:
        return None
    end = next((i for i in range(group + 1, len(lines)) if lines[i].strip() in {
        '分地区', '分行业', '分销售模式', '分渠道', '分业务'}), len(lines))
    rows, offsets = {}, {}
    sums = [0, 0]
    for i in (totals[0], *range(group + 1, end)):
        cells = list(re.finditer(r'\S+', lines[i]))
        if (len(cells) not in (5, 6) or any(
                not re.fullmatch(r'[+\-]?\d+(?:\.\d+)?[%％]|[-—]+', cells[j].group())
                for j in range(2, len(cells)) if j != 3)):
            return None
        label = cells[0].group()
        values = (cells[1].group(), cells[3].group())
        try:
            parsed = tuple(parse_cny_cell(x) for x in values)
        except ValueError:
            return None
        if i == totals[0]:
            total = parsed
            continue
        if label in rows:
            return None
        rows[label] = values
        base = sum(map(len, lines[:i]))
        offsets[label] = (base + cells[1].start(), base + cells[3].start())
        sums = [a + b for a, b in zip(sums, parsed)]
    if not rows or tuple(sums) != total:
        return None
    return RevenueGroup(start + 1, end, tuple(map(int, years)), unit[0], rows, offsets)


def revenue_label(row):
    return row if row.endswith('收入') else row + '营业收入'


def focus_query(query):
    if '分产品' in query and ('营业收入' in query or '营收' in query):
        return '营业收入构成'
    if '主要产品' in query and not any(t in query for t in ('主营业务', '主要业务', '收入', '原因', '销量')):
        return '主要产品为'
    return query


def disclosure_queries(query):
    """Keep the original terms first. A common filing heading is only a fallback."""
    return tuple(dict.fromkeys((query, focus_query(query))))


_GROUP = re.compile(r'^(?:主营业务)?分(?:地区|销售模式|行业|渠道|业务)(?:情况)?\s*$')
_NOTE = re.compile(r'^(?:主营业务)?分产品(?:情况|收入)?(?:变动|变化)?(?:的)?说明')
_UNITS = re.compile(r'^单位\s*[:：]\s*(?:人民币)?(万元|元)(?:\s+币种\s*[:：]\s*人民币)?\s*$')
_CHANGED = re.compile(r'(?:产品分类|分类口径|产品口径).{0,16}(?:发生变化|已调整|不可比)|上期数据不可比')


def product_windows(by_page, document):
    """Select disjoint unit, table and note fragments in a single authorized filing."""
    candidates = []
    for (doc, page), record in by_page.items():
        if doc != document or '主营业务分产品情况' not in record.normalized_text:
            continue
        lines = record.normalized_text.splitlines()
        for i, line in enumerate(lines):
            if line.strip() == '主营业务分产品情况' and any(
                    re.match(r'^分产品\s', s) and '营业收入' in s for s in lines[i+1:i+7]):
                candidates.append((page, i))
    if len(candidates) != 1:
        return []
    page, first = candidates[0]
    def lines_at(n):
        record = by_page.get((document, n))
        return record.normalized_text.splitlines() if record else []

    result = []
    def add(n, start, end):
        if start < end:
            result.append(dict(document_id=document, pdf_page=n, line_start=start+1, line_end=end))

    # The unit belongs to the combined table. Don't deliver the intervening industry rows.
    prior, current = lines_at(page-1), lines_at(page)
    before = ([(page-1, i, s) for i, s in enumerate(prior)] +
              [(page, i, s) for i, s in enumerate(current[:first])])[-22:]
    for n, i, text in reversed(before):
        if re.match(r'^单位\s*[:：]', text):
            if n == page and i == first-1:
                first = i
            else:
                add(n, i, i+1)
            break
        if re.search(r'利润表|资产负债表|现金流量表|^注[:：]|情况的说明|^合计\s', text):
            break
    for n in range(page, page+3):
        rows = lines_at(n)
        start = first if n == page else 0
        if not rows or (n != page and not any(re.search(r'\d[\d,]*\.\d{2}', s)
                                              or _GROUP.match(s) or _NOTE.match(s) for s in rows[:10])):
            break
        end = next((j for j in range(start, len(rows)) if _GROUP.match(rows[j]) or _NOTE.match(rows[j])
                    or re.match(r'^(?:注[:：]|[（(]\d+[）)]\.?\s|主营业务分.*的说明|.*(?:利润表|资产负债表)$)', rows[j])), len(rows))
        add(n, start, end)
        if end < len(rows):
            break
    last = result[-1]['pdf_page']
    for n in range(page, last+2):
        rows = lines_at(n)
        for i, line in enumerate(rows):
            if (n == page and i < first) or not (_NOTE.match(line) or _CHANGED.search(line)):
                continue
            if any(w['pdf_page'] == n and w['line_start'] <= i+1 <= w['line_end'] for w in result):
                continue
            end = next((j for j in range(i+1, min(i+10, len(rows))) if
                        re.match(r'^(?:主营业务|分地区|分行业|[（(]\d+[）)]|注[:：])', rows[j])), min(i+10, len(rows)))
            add(n, i, end)
            return result
    return result


def product_supplement(by_page, document, query, seen):
    """Search a reviewed table first, then disclosures elsewhere in the same approved document."""
    def unread(windows):
        fresh = []
        for w in windows:
            p = w['pdf_page']
            intervals = [(r['start'][0], r['end'][0]) for r in seen
                         if r['document_id'] == document and r['pdf_page'] == p]
            for line in range(w['line_start'], w['line_end']+1):
                if any(a <= line <= b for a, b in intervals):
                    continue
                if fresh and fresh[-1]['pdf_page'] == p and fresh[-1]['line_end']+1 == line:
                    fresh[-1]['line_end'] = line
                else:
                    fresh.append(dict(w, line_start=line, line_end=line))
        return fresh

    if first := unread(product_windows(by_page, document)):
        return first
    matches = []
    for (doc, p), record in by_page.items():
        if doc != document or '分产品' not in record.normalized_text:
            continue
        rows = record.normalized_text.splitlines()
        for i, line in enumerate(rows):
            if not (_NOTE.match(line) or re.search(r'分产品.{0,16}(?:营业收入|上年|上期)|营业收入.{0,12}分产品', line)):
                continue
            end = next((j for j in range(i+1, min(i+10, len(rows))) if
                        _GROUP.match(rows[j]) or re.match(r'^(?:主营业务分|分地区|分行业|[（(]\d+[）)])', rows[j])),
                       min(i+10, len(rows)))
            passage = '\n'.join(rows[i:end])
            if not re.search(r'(?:营业)?收入|营收', '\n'.join(rows[i:min(i+4, end)])):
                continue
            if re.search(r'直接材料|直接人工|制造费用|成本构成', passage):
                continue
            if '上年' in query and not re.search(r'上年|上期|同期|20\d{2}年.*20\d{2}年', passage):
                continue
            windows = unread([dict(document_id=doc, pdf_page=p, line_start=i+1, line_end=end)])
            if windows:
                matches.append((len(_pairs(query) & _pairs(passage)), windows))
    return max(matches, key=lambda m: m[0])[1] if matches else []


def _explained_cells(parts, year, unit):
    """A wrapped exchange table needs an independent label, year and amount check in its note."""
    from decimal import Decimal, ROUND_HALF_UP
    text = '\n'.join(parts)
    header = re.search(
        r'主营业务分产品情况\s+营业收\s+营业成\s+毛利率\s+入比上\s+本比上\s+毛利率比上年增减\s+'
        r'分产品\s+营业收入\s+营业成本\s+\(%\)\s+年增减\s+年增减\s+\(%\)\s+\(%\)\s+\(%\)', text)
    note = next((m for m in re.finditer(r'(?m)^.*$', text) if _NOTE.match(m[0])), None)
    if not header or not note or note.start() <= header.end():
        return
    notes = re.sub(r'\s+', '', text[note.start():])
    rows = text[header.end():note.start()]
    amounts = list(re.finditer(r'(?<![\d,.])([+-]?[\d,]+\.\d{2})[ \t]+([+-]?[\d,]+\.\d{2})'
                               r'[ \t]+[-\d.]+[ \t]+([+-]?\d+\.\d+)[ \t]+[-\d.]+', rows))
    if not amounts:
        return
    # PDF line wraps can place the label before and after the amount or across a page boundary.
    labels = re.sub(r'(?m)^(?:\d+\s*/\s*\d+|.*年度报告)$', '', rows)
    labels = re.sub(r'(?:增加|减少)[\d.]+个百分(?:点)?|(?m:^[ \t]*点$)|[+\-.,\d\s]+', '', labels)
    labels = labels.removesuffix('点')
    cells, pos = {}, 0
    for row in amounts:
        m = re.search(str(year)+r'年([^;；。]{1,70}?)收入为([\d.]+)亿元[,，]同比(增长|下降)约?([\d.]+)%', notes[pos:])
        if not m or not labels.startswith(m[1]) or (m[1], year) in cells:
            return
        labels = labels[len(m[1]):]
        pos += m.end()
        try:
            value = parse_cny_cell(row[1])
            parse_cny_cell(row[2])
            rounded = value.scaleb(-4 if unit == '万元' else -8).quantize(Decimal('.01'), rounding=ROUND_HALF_UP)
            if rounded != Decimal(m[2]) or Decimal(row[3]) != Decimal(m[4]) * (-1 if m[3] == '下降' else 1):
                return
        except (ValueError, ArithmeticError):
            return
        offset = header.end() + row.start(1)
        for index, part in enumerate(parts):
            if offset < len(part):
                cells[m[1], year] = index, offset, row[1]
                break
            offset -= len(part)+1
    if not labels and len(cells) == len(amounts):
        return unit, cells


def segment_cells(parts, year):
    """Map explicit product revenue columns to their original fragment and character offsets."""
    text = '\n'.join(parts)
    units = [s for s in text.splitlines() if re.match(r'^单位\s*[:：]', s)]
    if len(units) != 1 or not (unit := _UNITS.fullmatch(units[0])) or _CHANGED.search(text):
        return
    headers = [s for s in text.splitlines() if re.match(r'^分产品\s', s) and '营业收入' in s]
    if len(headers) != 1 or text.count('主营业务分产品情况') != 1:
        return
    columns = headers[0].split()[1:]
    years = [int(m[1]) for c in columns if (m := re.fullmatch(r'(\d{4})年度?营业收入', c))]
    if not years:
        return _explained_cells(parts, year, unit[1])
    if (year not in years or len(set(years)) != len(years) or not set(years) <= {year, year-1}
            or any(not re.fullmatch(r'(?:\d{4}年度?)?营业(?:成本|收入)|同比(?:增减)?|毛利率', c) for c in columns)):
        return
    cells, in_table = {}, False
    for index, part in enumerate(parts):
        for line in re.finditer(r'[^\n]+', part):
            row = line.group()
            if row == headers[0]:
                in_table = True
                continue
            if not in_table or re.fullmatch(r'\d+\s*/\s*\d+|.*年度报告', row):
                continue
            if _GROUP.match(row) or _NOTE.match(row) or row.startswith(('合计', '注：', '注:')):
                in_table = False
                continue
            tokens = list(re.finditer(r'\S+', row))
            if len(tokens) != len(columns)+1:
                return
            label = tokens[0].group()
            for col, value in zip(columns, tokens[1:]):
                if not (match := re.fullmatch(r'(\d{4})年度?营业收入', col)):
                    continue
                key = label, int(match[1])
                if key in cells:
                    return
                try:
                    parse_cny_cell(value.group())
                except ValueError:
                    return
                cells[key] = index, line.start()+value.start(), value.group()
    if cells:
        return unit[1], cells


def _pairs(text):
    compact = re.sub(r'[^一-鿿a-zA-Z]', '', text.replace('年度报告', '')).lower()
    return {compact[i:i + 2] for i in range(len(compact) - 1)}


def relevant(query, text):
    terms = _pairs(query)
    if len(terms) < 2:
        return query in text
    return len(terms & _pairs(text)) >= max(2, len(terms) * 0.35)


def disclosure_lines(query, text, start, end):
    """Return a score and a one-based inclusive range. An unrelated hit is not a fallback."""
    lines = text.splitlines()
    if any(line.strip() == '目录' for line in lines[:6]):
        return None
    target = focus_query(query)
    if not any(k in query for k in ('营业收入', '营收', '原因', '销量', '占比')):
        topic = '主要产品' if '主要产品' in query else (
            '主要业务' if any(s in query for s in ('公司主要业务', '主营业务')) else None)
        if topic:
            for i, line in enumerate(lines[:-1]):
                if not re.fullmatch(r'(?:\d+[、.]\s*)?' + topic, line.strip()):
                    continue
                last = next((j for j in range(i+1, min(i+12, len(lines))) if lines[j].endswith('。')), None)
                if last and any(s in ''.join(lines[i+1:last+1]) for s in ('公司', '产品', '主要', '包括')):
                    return 4, i+1, last+1
    if target == '营业收入构成':
        table = revenue_group(text)
        if table:
            return 3, table.start, table.end
        if '分产品' in query:
            return None
    for pos, line in enumerate(lines):
        if target not in line or re.search(r'[.·…]{3,}', line):
            continue
        stop = pos + 1
        while (stop < min(len(lines), pos + 6) and not lines[stop - 1].endswith(('。', '！', '？'))
               and not any(mark in lines[stop][:32] for mark in ('：', ':'))):
            stop += 1
        return 2, pos + 1, stop
    passage = '\n'.join(lines[start - 1:end])
    if not relevant(query, passage):
        return None
    terms = _pairs(query)
    matches = [terms & _pairs(line) for line in lines[start - 1:end]]
    if not matches:
        return None
    center = start - 1 + max(range(len(matches)), key=lambda i: len(matches[i]))
    first, last = max(start - 1, center - 7), min(end, center + 4)
    for i in range(center, first - 1, -1):
        if lines[i].strip().endswith('表') and terms & _pairs(lines[i]):
            first = i
            break
    if relevant(query, '\n'.join(lines[first:last])):
        return 1 + len(_pairs(lines[center]) & terms) / (len(terms) + 1), first + 1, last
