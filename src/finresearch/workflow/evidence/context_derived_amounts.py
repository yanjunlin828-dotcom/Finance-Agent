"""Reviewed table cell -> adopted EVIDENCE binding, without model-reported math.

Reference ranges are not acquired evidence. Actual adopted physical characters
must cover them before a current task EVIDENCE ref can carry a binding.
"""
from dataclasses import dataclass
from decimal import Decimal
import hashlib
import re
import unicodedata

from finresearch.contracts.derived_amounts import (
    ReviewedAmountRule, FrozenAmountRule, AmountBindingPlan, DerivedNumericBinding,
    PERIOD_COLUMNS, parse_cny_cell, standardize_cny)
from finresearch.contracts.metrics import stable_sha256
from finresearch.contracts.context_quality_v2 import SourceRange, EvidenceRegistry
from finresearch.workflow.evidence.context_evidence import _slice, _cells, _union, _covered, ref_key, quote_ranges

VERSION = 'context-derived-amounts-1'
SCHEMA_KEY = 'x-derived-amount-contract'


@dataclass(frozen=True)
class ParsedCell:
    source_range: SourceRange
    raw_literal: str
    raw_value: Decimal
    standard_value: Decimal
    fiscal_year: int
    period_kind: str
    header_sha256: str
    source_issuer: str


def income_row(text, label):
    """Two annual columns, with the label possibly on the line above the cells."""
    attributable = r'(?:1[、.])?归属于母公司(?:股东|所有者)的净利润'
    names = {'净利润': r'(?:[一二三四五六七八九十]+、)?净利润',
             '归属于母公司股东的净利润': attributable,
             '归属于母公司所有者的净利润': attributable}
    if label not in names:
        return None
    amount = r'([-+]?\d[\d,]*\.\d{2})'
    pattern = (r'^' + names[label] + r'(?:\(净亏损以[“"][-−][”"]号填(?:列\))?)?'
               + r'(?:[ \t]+|\n)' + amount + r'[ \t]+' + amount + r'[ \t]*$')
    matches = list(re.finditer(pattern, text, re.M))
    if len(matches) != 1:
        return None
    try:
        for token in matches[0].groups():
            parse_cny_cell(token)
    except ValueError:
        return None
    return matches[0]


def parse_reviewed_cell(sources, rule, *, line_allowed=None):
    """Only the declared whitespace table grammar; ambiguous layouts refuse."""
    # Frozen rules retain provenance fields. Revalidate their exact contract;
    # never relax extra=forbid or accept model-supplied frozen fields as review.
    rule_type = FrozenAmountRule if isinstance(rule, FrozenAmountRule) else ReviewedAmountRule
    rule = rule_type.model_validate(rule)
    if not sources or len({(s.company_id, s.fiscal_year, s.origin.document_id,
                           s.origin.document_sha256, s.origin.snapshot_id) for s in sources}) != 1:
        raise ValueError('金额表格上下文不能混合主体、报告期间或来源快照')
    if rule.syntax == 'SEGMENT_REVENUE_CNY_1':
        from finresearch.retrieval.disclosure import segment_cells, revenue_label
        parts = [s.text for s in sources]
        table = segment_cells(parts, sources[0].fiscal_year)
        key = rule.row_label, rule.fiscal_year
        if (line_allowed is not None or not table or table[0] != rule.source_unit or key not in table[1]
                or rule.label != revenue_label(rule.row_label) or rule.column_labels != (f'{rule.fiscal_year}年度',)):
            raise ValueError('分产品表格、口径或金额列不匹配')
        index, offset, literal = table[1][key]
        source = sources[index]
        start = source.origin.start + offset
        cell = source.origin.model_copy(update={'start': start, 'end': start + len(literal)})
        value = parse_cny_cell(literal)
        return ParsedCell(cell, literal, value, standardize_cny(value, table[0]), rule.fiscal_year,
                          'FLOW', stable_sha256(parts), source.issuer)
    if rule.syntax == 'PRODUCT_REVENUE_CNY_1':
        from finresearch.retrieval.disclosure import revenue_group, revenue_label
        if len(sources) != 1 or line_allowed is not None:
            raise ValueError('分产品取值须使用同一份独立披露表')
        source, = sources
        table = revenue_group(source.text)
        if (not table or table.years[0] != source.fiscal_year or table.unit != rule.source_unit
                or rule.column_labels != tuple(f'{year}年' for year in table.years)
                or rule.fiscal_year != table.years[rule.value_column] or rule.row_label not in table.rows
                or rule.label != revenue_label(rule.row_label)):
            raise ValueError('分产品标题、期间、单位或行列不匹配')
        literal = table.rows[rule.row_label][rule.value_column]
        value = parse_cny_cell(literal)
        start = source.origin.start + table.offsets[rule.row_label][rule.value_column]
        cell = source.origin.model_copy(update={'start': start, 'end': start + len(literal)})
        return ParsedCell(cell, literal, value, standardize_cny(value, table.unit), rule.fiscal_year,
                          'FLOW', hashlib.sha256(source.text.encode()).hexdigest(), source.issuer)
    units, headers, rows = set(), set(), []
    for source in sources:
        if rule.syntax == 'INCOME_CNY_1':
            if len(rule.column_labels) != 2 or rule.value_column > 1 or rule.source_unit != '元':
                raise ValueError('利润表只支持两期人民币元年度列')
            match = income_row(source.text, rule.row_label)
            if match:
                column = rule.value_column + 1
                first = source.line_start + source.text[:match.start()].count('\n')
                last = source.line_start + source.text[:match.end()].count('\n')
                if line_allowed and not all(line_allowed(source.origin.pdf_page, i) for i in range(first, last+1)):
                    raise ValueError('利润行超出对应报表')
                start, end = match.span(column)
                region = source.origin.model_copy(update={'start': source.origin.start + start,
                                                          'end': source.origin.start + end})
                rows.append((source, region, match[column], parse_cny_cell(match[column]), False))
        if re.search(r'(?:币种|货币|单位)\s*[:：]?\s*(?:美元|港元|港币|欧元|USD|HKD|EUR)', source.text):
            raise ValueError('当前金额语法不支持外币或币种转换')
        offset = 0
        for line_number, line in enumerate(source.text.splitlines(keepends=True), source.line_start):
            if line_allowed is not None and not line_allowed(source.origin.pdf_page, line_number):
                offset += len(line)
                continue
            content = line.rstrip('\r\n')
            normalized = unicodedata.normalize('NFKC', content).strip()
            if re.match(r'单位\s*:', normalized):
                unit = re.fullmatch(r'单位\s*:\s*(元|万元)(?:\s+币种\s*:\s*人民币)?', normalized)
                if unit is None:
                    raise ValueError('报表单位或币种声明不明确')
                units.add(unit.group(1))
            if all(content.count(label) == 1 for label in rule.column_labels):
                positions = [content.index(label) for label in rule.column_labels]
                if positions == sorted(positions):
                    mentioned_units = set(re.findall(r'(?:百万|亿|万|千)?元', normalized))
                    if mentioned_units - {rule.source_unit} or re.search(r'美元|港币|港元|欧元|USD|HKD|EUR', normalized):
                        raise ValueError('表头单位/币种与审阅规则冲突')
                    headers.add(content)
            leading = len(content) - len(content.lstrip())
            body = content[leading:]
            if rule.syntax != 'INCOME_CNY_1' and body.startswith(rule.row_label) and (len(body) == len(rule.row_label)
                    or body[len(rule.row_label)].isspace()):
                tail = body[len(rule.row_label):]
                amounts = []
                has_note_reference = False
                for index, token in enumerate(re.finditer(r'\S+', tail)):
                    if index == 0 and re.fullmatch(r'[〇零一二三四五六七八九十百千万]+、[0-9]+',
                                                   unicodedata.normalize('NFKC', token.group())):
                        has_note_reference = True
                        continue
                    try:
                        value = parse_cny_cell(token.group())
                    except ValueError:
                        if re.search(r'[0-9０-９()（）+−-]', token.group()):
                            raise ValueError('金额行含未声明的数值注记或拆开的符号')
                        continue
                    amounts.append((token, value))
                if len(amounts) != len(rule.column_labels):
                    raise ValueError('金额列数量与审阅表头不一致或金额语法不支持')
                token, value = amounts[rule.value_column]
                start = source.origin.start + offset + leading + len(rule.row_label) + token.start()
                region = source.origin.model_copy(update={'start': start, 'end': start + len(token.group())})
                rows.append((source, region, token.group(), value, has_note_reference))
            offset += len(line)
    if units != {rule.source_unit} or len(headers) != 1 or len(rows) != 1:
        raise ValueError('金额单位、表头或目标行缺失/不唯一；不得按相同数值猜位置')
    source, region, literal, value, has_note_reference = rows[0]
    header, = headers
    if has_note_reference:
        amount_columns = r'\s+'.join(re.escape(label) for label in rule.column_labels)
        if not re.search(r'(?<!\S)附注\s+' + amount_columns + r'(?!\S)', header):
            raise ValueError('金额行的附注编号与审阅表头列不匹配')
    label = rule.column_labels[rule.value_column]
    if label in PERIOD_COLUMNS:
        year_offset, period_kind = PERIOD_COLUMNS[label]
        year = source.fiscal_year + year_offset
    else:
        year, period_kind = int(label[:-2]), 'FLOW'
    if year != rule.fiscal_year or year > source.fiscal_year:
        raise ValueError('金额列期间与审阅财年不一致')
    return ParsedCell(region, literal, value, standardize_cny(value, rule.source_unit), rule.fiscal_year,
        period_kind, hashlib.sha256(header.encode('utf-8')).hexdigest(), source.issuer)


def freeze_amount_plan(packet, registry, declarations, source_lock_sha256):
    """Trusted C2 review only; do not add material, need or model permission."""
    registry = EvidenceRegistry.model_validate(registry)
    requirements = {(r.company_id, r.item_id): r for r in registry.requirements}
    rules, ids, meanings = [], set(), set()
    for declaration in declarations:
        requirement = requirements[(declaration['company_id'], declaration['item_id'])]
        for facet in declaration.get('facets', ()):
            if 'amount_rules' not in facet:
                continue
            raw_rules = facet['amount_rules']
            if not isinstance(raw_rules, (list, tuple)):
                raise ValueError('审阅金额规则必须为显式数组')
            frozen_facet = next(f for f in requirement.facets if f.facet_id == facet['facet_id'])
            for value in raw_rules:
                rule = ReviewedAmountRule.model_validate(value)
                meaning = requirement.item_id, rule.semantic_id, rule.fiscal_year
                if (not requirement.confirmed or rule.authority != requirement.authority
                        or rule.rule_id in ids or meaning in meanings
                        or rule.fiscal_year not in packet['spec']['scope']['fiscal_years']):
                    raise ValueError('金额审阅权限、唯一身份或任务期间不一致')
                if rule.alternative_index >= len(frozen_facet.alternatives):
                    raise ValueError('金额规则选择了不存在的冻结范围组合')
                group = frozen_facet.alternatives[rule.alternative_index]
                if any(i >= len(group) for i in rule.region_indexes):
                    raise ValueError('金额规则选择了不存在的原文范围')
                regions = tuple(group[i] for i in rule.region_indexes)
                sources = tuple(_slice(packet, r) for r in regions)
                if any(s.company_id != requirement.company_id for s in sources):
                    raise ValueError('金额规则不能跨公司')
                cell = parse_reviewed_cell(sources, rule)
                rules.append(FrozenAmountRule(**rule.model_dump(mode='json'), company_id=requirement.company_id,
                    item_id=requirement.item_id, facet_id=frozen_facet.facet_id, reference_regions=regions,
                    reference_text_sha256=tuple(s.text_sha256 for s in sources), reference_value_range=cell.source_range,
                    reference_value_sha256=hashlib.sha256(cell.raw_literal.encode('utf-8')).hexdigest(),
                    header_sha256=cell.header_sha256))
                ids.add(rule.rule_id); meanings.add(meaning)
    if not rules:
        return None
    return AmountBindingPlan(company_id=packet['company_id'], spec_sha256=stable_sha256(packet['spec']),
        source_lock_sha256=source_lock_sha256, registry_sha256=stable_sha256(registry.model_dump(mode='json')),
        rules=tuple(sorted(rules, key=lambda r: (r.item_id, r.rule_id))))


def _clipped_ranges(source, required):
    positions = list(_cells(source).items())
    runs, start = [], None
    for index, (position, char) in enumerate([*positions, (None, None)]):
        included = position is not None and required.get(position) == char
        if included and start is None:
            start = index
        elif not included and start is not None:
            runs.append(source.origin.model_copy(update={'start': source.origin.start + start,
                                                        'end': source.origin.start + index}))
            start = None
    return runs


def derive_bindings(packet, registry, plan, uses, *, projection):
    """Caller must first pass C4 business + adoption gates; no persistence here."""
    if plan is None:
        return ()
    plan = AmountBindingPlan.model_validate(plan)
    registry = EvidenceRegistry.model_validate(registry)
    if (plan.company_id != packet['company_id'] or plan.spec_sha256 != stable_sha256(packet['spec'])
            or plan.registry_sha256 != stable_sha256(registry.model_dump(mode='json'))):
        raise ValueError('派生金额计划不属于当前冻结任务/范围')
    frozen_sources = {s.origin.model_dump_json(): s for s in registry.slices}
    quotes = {q['quote_id']: q for q in packet['quote_units']}
    result = []
    for rule in plan.rules:
        reference = tuple(frozen_sources[r.model_dump_json()] for r in rule.reference_regions)
        if tuple(s.text_sha256 for s in reference) != rule.reference_text_sha256:
            raise ValueError('金额原审阅文本摘要变化')
        required = _union(_cells(s) for s in reference)
        eligible, scopes = [], {}
        for use in uses:
            use = use.model_dump(mode='json') if hasattr(use, 'model_dump') else use
            if (use['company_id'], use['item_id']) != (rule.company_id, rule.item_id) or rule.facet_id not in use['facet_ids']:
                continue
            regions = [r for q in use['quote_ids'] for r in quote_ranges(packet, quotes[q])]
            for identifier in use['source_slice_ids']:
                if identifier not in projection['manifest']['source_slice_ids']:
                    raise ValueError('金额来源不是当前交付并实际采用的SourceSlice')
                regions.append(projection['payload']['source_slices'][identifier]['origin'])
            sources = tuple(_slice(packet, r) for r in regions)
            finding_key = stable_sha256(use['finding_ref'])
            scopes.setdefault(finding_key, []).extend(sources)
        for key, sources in scopes.items():
            if _covered(required, _union(_cells(s) for s in sources)):
                eligible.append(key)
        # An income row and its header can be separate adopted excerpts. Keep
        # the amount on the row's finding and share only its own frozen header.
        if not eligible and rule.syntax == 'INCOME_CNY_1' and len(reference) == 2:
            header, row = map(_cells, reference)
            heading = next((s for group in scopes.values() for s in group if _covered(header, _cells(s))), None)
            if heading:
                for key, sources in scopes.items():
                    if any(_covered(row, _cells(s)) for s in sources):
                        scopes[key] = [*sources, heading]
                        eligible.append(key)
        if not eligible and rule.syntax == 'SEGMENT_REVENUE_CNY_1':
            # Keep the fact attached to its amount row, with the header and note
            # only when all parts of this exact facet were adopted by this item.
            adopted = [s for group in scopes.values() for s in group]
            if _covered(required, _union(_cells(s) for s in adopted)):
                value_cells = _cells(_slice(packet, rule.reference_value_range))
                for key, sources in scopes.items():
                    if any(_covered(value_cells, _cells(s)) for s in sources):
                        scopes[key] = adopted
                        eligible.append(key)
        if not eligible:
            continue
        cell = parse_reviewed_cell(reference, rule)
        if (cell.source_range != rule.reference_value_range or cell.header_sha256 != rule.header_sha256
                or hashlib.sha256(cell.raw_literal.encode('utf-8')).hexdigest() != rule.reference_value_sha256):
            raise ValueError('金额冻结表格/单元格发生变化')
        reference_value = next(s for s in reference if s.origin.source_ref == cell.source_range.source_ref
                               and s.origin.locator_index == cell.source_range.locator_index
                               and s.origin.start <= cell.source_range.start < cell.source_range.end <= s.origin.end)
        value_source = reference_value.model_copy(update={'origin': cell.source_range, 'text': cell.raw_literal,
            'text_sha256': hashlib.sha256(cell.raw_literal.encode('utf-8')).hexdigest(),
            'line_start': reference_value.line_start + reference_value.text[:cell.source_range.start-reference_value.origin.start].count('\n'),
            'column_start': len(reference_value.text[:cell.source_range.start-reference_value.origin.start].rsplit('\n',1)[-1])
                + (reference_value.column_start if '\n' not in reference_value.text[:cell.source_range.start-reference_value.origin.start] else 0)})
        value_cells = _cells(value_source)
        common = dict(plan_sha256=stable_sha256(plan.model_dump(mode='json')),
            rule_sha256=stable_sha256(rule.model_dump(mode='json')), rule_id=rule.rule_id,
            review_basis_sha256=rule.review_basis_sha256, company_id=rule.company_id, item_id=rule.item_id,
            facet_id=rule.facet_id, semantic_id=rule.semantic_id, label=rule.label, fiscal_year=rule.fiscal_year,
            period_kind=cell.period_kind,
            source_issuer=cell.source_issuer, raw_literal=cell.raw_literal,
            raw_literal_sha256=hashlib.sha256(cell.raw_literal.encode('utf-8')).hexdigest(), raw_value=cell.raw_value,
            source_unit=rule.source_unit, standard_value=cell.standard_value, header_sha256=cell.header_sha256)
        # Keep equivalent physical rows bound to their distinct adopted versions.
        grouped = {}
        for finding in sorted(eligible):
            actual = scopes[finding]
            candidates = [region for s in actual for region in _clipped_ranges(s, value_cells)
                          if region.end - region.start == len(cell.raw_literal)]
            if not candidates:
                raise ValueError('金额字符没有单一实际采用EVIDENCE范围，不创建虚构引用')
            candidates.sort(key=lambda r: (ref_key(r.source_ref), r.locator_index, r.start, r.end))
            context = {r.model_dump_json():r for s in actual for r in _clipped_ranges(s, required)}
            provenance = dict(source_range=candidates[0], context_ranges=tuple(context[k] for k in sorted(context)))
            key = stable_sha256({k: (v.model_dump(mode='json') if hasattr(v,'model_dump')
                else [r.model_dump(mode='json') for r in v]) for k,v in provenance.items()})
            grouped.setdefault(key, (provenance, []))[1].append(finding)
        for key in sorted(grouped):
            provenance, findings = grouped[key]
            values = dict(**common, **provenance, finding_keys=tuple(findings))
            temporary = DerivedNumericBinding.model_construct(binding_id='0'*64, **values)
            identifier = stable_sha256(temporary.model_dump(mode='json', exclude={'binding_id'}))
            result.append(DerivedNumericBinding(binding_id=identifier, **values))
    return tuple(result)
