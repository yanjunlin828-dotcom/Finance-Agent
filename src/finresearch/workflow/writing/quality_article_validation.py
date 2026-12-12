"""Q6 hard binding gates plus clause-level semantic review evidence.

Exact scopes/slots/quotes/qualifiers are mechanical guarantees. The small known
risk screen is deliberately not a universal financial-semantic classifier.
"""
import re
from finresearch.contracts.quality_v1 import ArticleDraftQuality
from finresearch.workflow.projection.analysis_packets import ref_key, owner
from finresearch.workflow.analysis.analysis_validation import is_qualitative_qualifier, metadata_spacing, screen_source_labels
from finresearch.workflow.writing.final_packets import OBSERVATION_LABELS
from finresearch.workflow.writing.quality_final import closure, CONNECTIVE_PHRASES, ORGANIZATIONAL_HEADINGS
from finresearch.workflow.evidence.evidence_units import verify_unit


KNOWN_RISK_POLICY = 'known-financial-risks-2'
# Linguistic scope only, never a business/financial threshold. This bounded
# screen does not certify arbitrary negation, quotation or causal semantics.
_NEG = r'(?:不能|不应|不得|不宜|不可以|不可|无法|不足以|尚未|未能|没有|并未|并非|不是|不构成|不等于|不等同(?:于)?|并不|不要|请勿)'
_FILL = r'(?:(?:据此|直接|简单|单独|充分|独立|已经|已|就|会|可|再|进一步|完全))*'
_DOUBLE = re.compile(r'不能不|不得不|(?:并非|不是)(?:不能|没有|未能|不等于|不等同(?:于)?)|不能(?:说|认为|认定).{0,16}(?:不是|并非|不等于|不等同(?:于)?)')
_CLAUSES = re.compile(r'[，。；;！？!?\n]+|(?<!\d),(?!\d)|但是|然而|不过|却|而是|而且|并且|同时|(?<!不)但')
_DENIAL_AFTER = re.compile(r'^\s*[”’"\']?(?:这一|这种|该|的)?(?:说法|称呼|表述|推断|结论|判断)?(?:是|并)?(?:不成立|不适用|不准确|不正确|错误|没有依据|不能成立|不是正确|不是准确|尚未确定|尚未确认|尚未查明)')
_CLAIM_DENIAL_AFTER = re.compile(r'^[^。！？；]{0,56}(?:这一|这种)(?:说法|推断|结论|判断)(?:是|并)?(?:不成立|不正确|不准确|错误|没有依据)$')


# A negated evidence verb may govern a noun or a simple causal assertion. Use
# bounded financial noun phrases so a new assertion cannot intervene.
_UNRESOLVED = (r'(?P<outer>并非|不是|没有|并未|不能|不得|不)?'
    + r'(?:不能|无法|难以|不足以|未能|尚未|并未|没有|不)' + _FILL + r'(?:识别|辨明|确定|判定|证实)(?:出)?')
_QUANTITY = (r'(?:营业收入|收入|营收|利润|成本|订单|销量|采购付款|采购|预付款?|应付款?|经营净现金流|现金流|现金支出|比率|指标)'
    + r'(?:增长|增加|减少|变化|变动|下降|上升|下滑)?')
_NON_PROOF = re.compile(
    r'(?:(?:上述|该|现有)?(?:公司披露|年报披露|披露|资料|数据|表格|证据|摘录|计算|结果))?'
    r'(?:也|亦)?不构成对(?:' + _QUANTITY + r'|增长|变动|变化|下降|上升|下滑)?(?:原因|成因|机制|驱动因素)的')
_CAUSE_NOUN = re.compile(_UNRESOLVED + r'(?:' + _QUANTITY + r'的)?(?:(?:具体|实际|主要|直接|业务|经营)的?){0,3}$')
_CAUSE_SUBJECT = re.compile(_UNRESOLVED + r'(?:是否)?(?:由)?' + _QUANTITY + r'$')
_PERIOD = r'(?:(?:比较|报告|本|上|当)年度?的?)?'
_RATE_MODIFIER = r'(?:(?:当年度|本年度|报告期|当年|当期|本年|本期|客户|企业|公司|销售|货款|实际|真实|真正|所谓)(?:的)?){0,4}'
_RATE_NOUN = re.compile(_UNRESOLVED + _PERIOD + _RATE_MODIFIER + r'$')
_RATE_UNVERIFIED = re.compile(r'(?:目前|暂时|仍然|仍|也)?(?:无法|难以|不能|未能|尚未|未)'
    r'(?:得到)?(?:直接|独立)?(?:核实|核验|确认|确定|验证)')


def _predicate_denied(clause, start, end):
    prefix = clause[:start]
    predicate, rest = clause[start:end], clause[end:].strip()
    if (_DOUBLE.search(prefix)
            or re.search(r'(?:并非|不是|没有|并未|未曾|不曾)不' + _FILL + r'$', prefix)):
        return False
    outer_denial = re.match(r'\s*(?:并非|不是|不能说|不能认为|不得称|否认)', prefix)
    if (predicate == '独立证明' and outer_denial
            and _NON_PROOF.fullmatch(prefix[outer_denial.end():].strip())):
        return False
    noun_denial = (predicate == '独立证明'
        and (_NON_PROOF.fullmatch(prefix.strip())
             or re.search(_NEG + _FILL + r'(?:作为|视为|当作|当成|等同于)(?:[^，。；;！？!?]{1,56}的)?$', prefix))
        and not rest.strip('”’」』').strip())
    governed = None
    if predicate in {'驱动', '主要原因'} and rest in {'', '因素'}:
        governed = _CAUSE_NOUN.search(prefix)
    elif predicate in {'驱动', '导致', '造成'} and re.fullmatch(_QUANTITY, rest):
        governed = _CAUSE_SUBJECT.search(prefix)
    if governed:
        return governed['outer'] is None
    return bool(noun_denial or re.search(_NEG + _FILL + r'$', prefix)
        # Bare 不 applies only immediately to this predicate (with the same
        # bounded adverbs). 不但/不仅/不无 cannot match this suffix.
        or re.search(r'(?<!不)不' + _FILL + r'$', prefix)
        or re.search(_NEG + _FILL + r'(?:证明|确认|认定|表明|断言|说明|推断|声称|说|认为|把|将)[^。！？；]{0,56}$', prefix)
        or re.search(_NEG + r'(?:根据|依据|凭借|仅凭)[^。！？；]{0,56}$', prefix)
        or re.search(r'(?:没有|尚无|缺乏|缺少)(?:足够|充分|独立|实际)?(?:证据|依据)(?:可以|能够|能)?(?:证明|表明|确认|说明|支持|认定)[^。！？；]{0,56}$', prefix)
        or re.search(r'(?:不是|并非)[^。！？；]{0,56}$', prefix)
        or re.search(r'(?:没有|尚未|未能|并未)(?:发现|找到|获得|取得|提供|得到|完成)[^。！？；]{0,56}$', prefix)
        or _DENIAL_AFTER.search(clause[end:])
        or _CLAIM_DENIAL_AFTER.search(clause[end:]))


def _label_denied(clause, start, end):
    prefix = clause[:start]
    # Bounded noun modifiers, not an arbitrary span that could hide an
    # intervening affirmative predicate ("不是成本率而是销售回款率").
    modifier = _RATE_MODIFIER
    if (_DOUBLE.search(prefix) or re.search(
            r'(?:并非|不是|并不是|没有|并未|未曾|不曾)(?:不是|并非|不等于|不等同(?:于)?|不构成)' + modifier + r'$', prefix)):
        return False
    label = r'(?:称为|叫作|叫做|视为|等同于|当作|当成|理解为|解读为|解释为|认定为|表述为|表示为)'
    # Only the rate noun itself may be the subject of this unresolved predicate.
    if (re.fullmatch(_PERIOD + modifier, prefix.strip())
            and _RATE_UNVERIFIED.fullmatch(clause[end:].strip())):
        return True
    if not clause[end:].strip():
        noun = _RATE_NOUN.search(prefix)
        if noun:
            return noun['outer'] is None
    return bool(re.search(r'(?:不是|并非|不等于|不等同(?:于)?|不构成)' + modifier + r'$', prefix)
        or re.search(_NEG + _FILL + label + modifier + r'$', prefix)
        or re.search(_NEG + r'(?:把|将|根据|依据|仅凭)[^。！？；]{0,56}' + label + modifier + r'$', prefix)
        or re.search(_NEG + r'(?:认为|说|认定)[^。！？；]{0,56}(?:是|为)' + modifier + r'$', prefix)
        or _DENIAL_AFTER.search(clause[end:])
        or re.search(r'^(?:明显|大幅|持续)?(?:上升|下降|提高|降低|改善|恶化|增加|减少)(?:这一|这种)(?:说法|推断|结论|判断)(?:是|并)?(?:不成立|不准确|不正确|没有依据)$', clause[end:]))


def known_risks(text: str, classes: set[str], fields: set[str], *, growth_gap_periods=None) -> list[str]:
    errors = []
    descriptive = bool(classes) and classes <= {'DESCRIPTIVE_RELATION'}
    for clause in filter(None, _CLAUSES.split(text)):
        if growth_gap_periods is not None and len(growth_gap_periods) < 2:
            label = (r'(?:(?:增长率|增速)?(?:差距|差额|缺口))' if 'revenue_ocf_growth_gap_pp' in fields
                     else r'(?:增长率|增速)(?:差距|差额|缺口)')
            for match in re.finditer(label + r'[^。！？；]{0,6}(?P<change>扩大|缩小|加大|收窄)', clause):
                if not _predicate_denied(clause, match.start('change'), match.end('change')):
                    errors.append('增长率缺口变化缺少另一组实际期间比较')
        for match in re.finditer(r'已经证实|已证实|证明原因|必然|肯定导致|确认了原因|已确认全部|独立证明', clause):
            if not _predicate_denied(clause, match.start(), match.end()):
                errors.append('转述升级确定性或独立因果证明')
        if descriptive:
            for match in re.finditer(r'拖累|导致|造成', clause):
                if (re.search(r'预付|应付|账龄', clause[:match.start()])
                        and re.search(r'现金流|现金支出|支付增加', clause)
                        and not _predicate_denied(clause, match.start(), match.end())):
                    errors.append('预付/应付存量或账龄构成不能直接证明当年现金流拖累')
            for match in re.finditer(r'导致|驱动|造成|主要原因', clause):
                if not _predicate_denied(clause, match.start(), match.end()):
                    errors.append('描述性命题不能首次创造经营原因')
        if any(f.startswith('ocf_revenue_ratio') for f in fields):
            for match in re.finditer(r'回款率', clause):
                if not _label_denied(clause, match.start(), match.end()):
                    errors.append('经营现金流净额与收入比率不能改称回款率')
        for match in re.finditer(r'(?:占总资产比例|总资产占比)(?P<claim>就是|即为|代表|说明).*客户预付(?:款)?比例', clause):
            if not _predicate_denied(clause, match.start('claim'), match.end()):
                errors.append('总资产占比不能改称客户预付款比例')
        for match in re.finditer(r'说明|证明|意味着', clause):
            if (re.search(r'预付|应付', clause[:match.start()])
                    and re.search(r'采购.*付款|购买.*现金', clause[match.end():])
                    and not _predicate_denied(clause, match.start(), match.end())):
                errors.append('期末存量不能直接推出支付流量')
    # A negative trading recommendation is still a recommendation. Preserve the
    # existing prohibition rather than exempting these words by a negation cue.
    if re.search(r'买入|卖出|目标价|稳赚|推荐购买|优劣排名', text):
        errors.append('禁止交易建议或新增综合排名')
    return errors


def _screen_registered_growth_formula(text, company, basis):
    """Recognize percentage scaling only within the bound annual-growth formula."""
    for record in basis.values():
        payload = record.payload
        if payload.kind != 'CALCULATION':
            continue
        calc = payload.calculation
        if ((calc.formula_id, calc.expression, calc.output_unit, calc.status, calc.company_id)
                != ('period_growth_v1', '(current - previous) / abs(previous)', 'RATIO', 'VALID', company)
                or len(payload.dependencies) != 2):
            continue
        inputs = [basis.get(ref_key(ref)) for ref in payload.dependencies]
        if any(item is None or item.payload.kind != 'OBSERVATION' for item in inputs):
            continue
        current, previous = (item.payload.observation for item in inputs)
        if (current.metric_id != previous.metric_id
                or (previous.fiscal_year, current.fiscal_year) != calc.comparison_period
                or current.company_id != company or previous.company_id != company
                or previous.standard_value is None or previous.standard_value <= 0):
            continue
        label = re.escape(OBSERVATION_LABELS[current.metric_id])
        latter = f'{current.fiscal_year}年(?:度)?[ \\t\\u3000]*{label}'
        former = f'{previous.fiscal_year}年(?:度)?[ \\t\\u3000]*{label}'
        text = re.sub(
            r'(?:计算)?公式(?:为|是)[ \t\u3000]*[:：]?[ \t\u3000]*[（(][ \t\u3000]*'
            + latter + r'[ \t\u3000]*[-－−][ \t\u3000]*' + former
            + r'[ \t\u3000]*[)）][ \t\u3000]*[÷/][ \t\u3000]*' + former
            + r'[ \t\u3000]*×[ \t\u3000]*100[%％](?=[ \t\u3000]*(?:[。；，！？,;]|$))',
            '', text)
    return text


def _screen_writer_prose(text, company, scope, basis, effective):
    text = metadata_spacing(text)
    if '页' in text:
        def locations(records):
            return [loc for record in records.values()
                    if record.payload.kind == 'EVIDENCE' and record.payload.company_id == company
                    for loc in record.payload.locators]

        text = screen_source_labels(text, locations(basis), locations(effective))
    text = _screen_registered_growth_formula(text, company, basis)
    return is_qualitative_qualifier(text, company, scope.fiscal_years, (), {}, as_of=scope.as_of)


def validate(prepared, draft: ArticleDraftQuality) -> dict:
    return _validate(prepared, draft, complete=True)


def validate_paragraph_view(prepared, draft) -> dict:
    """Original local rules only; never an ArticleStore acceptance result."""
    result = _validate(prepared, draft, complete=False)
    result['scope_accepted'] = result.pop('accepted')
    result.update(full_response_accepted=False, execution_allowed=False,
        not_checked=['GLOBAL_ITEM_COVERAGE', 'GLOBAL_REQUIRED_QUALIFIERS', 'PUBLICATION'])
    return result


def _validate(prepared, draft, *, complete, qualifier_requirements=None, local_content=None):
    """Current frozen refs -> structural verdict + complete inspectable review."""
    packet, identity = prepared.packet, prepared.identity
    errors, review = [], []
    effective = {ref_key(r.ref): r for r in packet.effective_records if r.lifecycle == 'CURRENT'}
    items = {(o.company_id, o.item_id): o for o in packet.answer_outline}
    slots = {s.number_slot_id: s for s in packet.number_slots}
    units = {u.quote_id: u for u in packet.quote_units}
    qualifiers = {q.qualifier_id: q for q in packet.qualifiers}
    native = draft.authoring_mode == 'AI_PARAGRAPHS'
    authored_review = []
    document_qualifiers = {q for p in draft.paragraphs for s in p.segments
        if s.kind == 'AUTHORED_QUALIFIER' and s.scope == 'DOCUMENT' for q in s.qualifier_ids}
    used_qualifiers, paragraph_items, paragraph_content_items = set(), {}, {}
    if draft.final_revision != packet.final_revision or draft.final_packet_sha256 != identity.packet_sha256:
        errors.append('草稿未绑定冻结资料包/revision')

    def content_error(paragraph_id, place, message):
        error = place + '：' + message
        errors.append(error)
        if local_content is not None and message != '禁止交易建议或新增综合排名':
            local_content.setdefault(paragraph_id, []).append(error)

    def bound(refs, ids, basis=()):
        reached = closure(refs, effective)
        companies = {owner(effective[ref_key(r)]) for r in refs if ref_key(r) in effective}
        if len(companies) != 1 or None in companies or any(ref_key(r) not in effective or r.kind not in {'PHENOMENON', 'JUDGMENT'} for r in refs):
            errors.append('主张必须绑定同公司当前命题')
            return reached, set()
        company = next(iter(companies)); pairs = {(company, item) for item in ids}
        for pair in pairs:
            outline = items.get(pair)
            available = closure(outline.finding_refs, effective) if outline else {}
            if outline is None or any(ref_key(r) not in available for r in refs):
                errors.append('主张超出本问项成果范围')
        allowed = {k for k, r in reached.items() if r.ref.kind in {'EVIDENCE', 'OBSERVATION', 'CALCULATION'}}
        allowed.update(ref_key(rel.source_ref) for rel in packet.relations if rel.judgment_ref in refs and rel.relation != 'IRRELEVANT')
        if any(ref_key(r) not in allowed or r.kind not in {'EVIDENCE', 'OBSERVATION', 'CALCULATION'} for r in basis):
            errors.append('子句依据不属于绑定命题的原始证据闭包')
        return reached, pairs

    for paragraph in draft.paragraphs:
        pairs, content_pairs, segments = set(), set(), paragraph.segments
        present = {s.qualifier_id for s in segments if s.kind == 'QUALIFIER'} | {
            q for s in segments if s.kind == 'AUTHORED_QUALIFIER' for q in s.qualifier_ids}
        positions = {q: [i for i, s in enumerate(segments) if s.kind == 'QUALIFIER' and s.qualifier_id == q] for q in present}
        headings = set(ORGANIZATIONAL_HEADINGS) | {i.question for i in packet.spec.answer_items}
        if paragraph.optional_heading and paragraph.optional_heading not in headings:
            errors.append('标题须使用组织性标题或登记问项，不能新增断言')
        for index, segment in enumerate(segments):
            place = f'{paragraph.paragraph_id}/{index}'
            if segment.kind in {'PROSE', 'CONNECTIVE', 'AUTHORED_QUALIFIER'}:
                text = segment.text
                if re.search(r'https?://|<|>|\]\(|javascript:', text, re.I):
                    errors.append(place + '：不允许链接/HTML')
            if segment.kind == 'CONNECTIVE':
                if segment.text not in CONNECTIVE_PHRASES:
                    errors.append(place + '：连接语不得包含新的财务断言')
            elif segment.kind == 'QUALIFIER':
                if native:
                    errors.append(place + '：自然段模式不允许程序补写限定')
                q = qualifiers.get(segment.qualifier_id)
                if q is None:
                    errors.append(place + '：未知限定')
                else:
                    used_qualifiers.add(q.qualifier_id)
                    pairs.update((c, i) for c, i in items if (not q.company_ids or c in q.company_ids) and i in q.item_ids)
                    # Prevent unconstrained financial amounts in model-written
                    # limitation text from bypassing NUMBER/QUOTE slots.
                    company = q.company_ids[0] if q.company_ids else packet.spec.scope.companies[0]
                    if not is_qualitative_qualifier(metadata_spacing(q.requirement.detail), company, packet.spec.scope.fiscal_years,
                            (*q.requirement.refs, *q.applies_to_refs), {k:r.payload for k,r in effective.items()},
                            as_of=packet.spec.scope.as_of):
                        errors.append(place + '：限定文字包含未绑定财务数量')
            elif segment.kind == 'AUTHORED_QUALIFIER':
                from finresearch.workflow.writing.quality_native_writer import DOCUMENT_REASONS
                if not native:
                    errors.append(place + '：旧作者协议不能冒用AI原写限定')
                actual = [qualifiers[q] for q in segment.qualifier_ids if q in qualifiers]
                if len(actual) != len(set(segment.qualifier_ids)) or len(set(segment.qualifier_ids)) != len(segment.qualifier_ids):
                    errors.append(place + '：AI限定身份缺失或重复')
                companies = {c for q in actual for c in q.company_ids}
                if len(companies) > 1:
                    errors.append(place + '：AI限定串用不同公司')
                if segment.scope == 'DOCUMENT' and (any(s.kind != 'AUTHORED_QUALIFIER' for s in segments)
                        or any(q.requirement.reason_code not in DOCUMENT_REASONS for q in actual)):
                    errors.append(place + '：共享边界段包含事实或不能移走的具体限制')
                for q in actual:
                    used_qualifiers.add(q.qualifier_id)
                    pairs.update((c, i) for c, i in items if (not q.company_ids or c in q.company_ids) and i in q.item_ids)
                    company = q.company_ids[0] if q.company_ids else packet.spec.scope.companies[0]
                    if not is_qualitative_qualifier(metadata_spacing(segment.text), company, packet.spec.scope.fiscal_years,
                            (*q.requirement.refs, *q.applies_to_refs), {k:r.payload for k,r in effective.items()},
                            as_of=packet.spec.scope.as_of):
                        content_error(paragraph.paragraph_id, place, 'AI限定包含未绑定财务数量')
                for error in known_risks(segment.text, {'ATTRIBUTED_EXPLANATION'}, set()):
                    content_error(paragraph.paragraph_id, place, error)
                authored_review.append({'place': place, 'text': segment.text, 'scope': segment.scope,
                    'original_qualifiers': [q.model_dump(mode='json') for q in actual],
                    'coverage_authority': 'MODEL_DECLARED_NOT_CERTIFIED',
                    'review_required': ['改写是否保留具体边界', '公司/问项/范围是否清楚', '是否引入新事实或相反含义']})
            elif segment.kind == 'QUOTE':
                unit = units.get(segment.quote_id)
                if unit is None or unit.completeness != 'COMPLETE':
                    errors.append(place + '：未知或不完整引用')
                    continue
                try:
                    verify_unit(unit, packet.effective_records, sections=packet.source_sections, page_line_counts=packet.page_line_counts)
                except ValueError as exc:
                    errors.append(place + '：' + str(exc))
                companies = {owner(effective[ref_key(r)]) for r in unit.source_refs if ref_key(r) in effective}
                if len(companies) != 1:
                    errors.append(place + '：引用串公司')
                    continue
                company = next(iter(companies))
                for item in segment.item_ids:
                    outline = items.get((company, item))
                    if outline is None or unit.quote_id not in outline.quote_ids:
                        errors.append(place + '：原文不属于本问项')
                    pairs.add((company, item))
                    if not native:
                        content_pairs.add((company, item))
                    if outline and not native and not set(outline.qualifier_ids) <= present:
                        errors.append(place + '：引用遗漏本问项的重要限定')
            elif segment.kind == 'NUMBER':
                slot = slots.get(segment.number_slot_id)
                reached, actual_pairs = bound(segment.claim_refs, segment.item_ids)
                pairs.update(actual_pairs)
                content_pairs.update(actual_pairs)
                if slot is None or (slot.company_id, slot.fiscal_year, slot.allowed_format) != (segment.company_id, segment.fiscal_year, segment.format):
                    errors.append(place + '：数字槽公司/期间/格式不符')
                elif ref_key(slot.record_ref) not in reached or any(slot.record_ref not in items[p].number_refs for p in actual_pairs if p in items):
                    errors.append(place + '：数字槽不属于本命题/问项依据')
                else:
                    from finresearch.workflow.writing.quality_number_format import format_quality_number
                    try:
                        format_quality_number(segment, effective[ref_key(slot.record_ref)], packet, slot)
                    except ValueError as exc:
                        errors.append(place + '：' + str(exc))
                    neighbours = [s for s in segments[max(0, index - 1):index + 2] if s.kind == 'PROSE']
                    if not any(any(set(segment.claim_refs) <= set(c.claim_refs) and set(segment.item_ids) <= set(c.item_ids) for c in s.clauses) for s in neighbours):
                        errors.append(place + '：自然句数字缺少邻接的同命题子句')
            elif segment.kind == 'PROSE':
                if not native and len(segment.text) < 2:
                    errors.append(place + '：旧转述文字长度不足')
                covered = set()
                for clause in segment.clauses:
                    span = segment.text[clause.start:clause.end]
                    if covered & set(range(clause.start, clause.end)):
                        errors.append(place + '：子句范围重叠')
                    covered.update(range(clause.start, clause.end))
                    if len(re.findall(r'[。！？；]', span.rstrip('。！？； '))) > 0:
                        errors.append(place + '：多个独立句子需要分别绑定')
                    reached, actual_pairs = bound(clause.claim_refs, clause.item_ids, clause.basis_refs)
                    pairs.update(actual_pairs)
                    content_pairs.update(actual_pairs)
                    if not clause.basis_refs:
                        errors.append(place + '：转述子句缺少实际原始依据')
                    company = next(iter(actual_pairs))[0] if actual_pairs else packet.spec.scope.companies[0]
                    if not _screen_writer_prose(span, company, packet.spec.scope, closure(clause.basis_refs, reached), effective):
                        content_error(paragraph.paragraph_id, place, '财务数量必须走登记槽或精确引用')
                    claims = [effective[ref_key(r)] for r in clause.claim_refs if ref_key(r) in effective]
                    classes = {getattr(r.payload, 'claim_class', 'DESCRIPTIVE_RELATION') for r in claims}
                    fields = {s.metric_or_slot for s in slots.values() if ref_key(s.record_ref) in reached}
                    periods = {tuple(r.payload.calculation.comparison_period) for r in reached.values()
                        if r.ref.kind=='CALCULATION' and r.payload.slot=='revenue_ocf_growth_gap_pp'}
                    for error in known_risks(span, classes, fields, growth_gap_periods=periods):
                        content_error(paragraph.paragraph_id, place, error)
                    if native:
                        from finresearch.workflow.writing.quality_native_writer import required_qualifiers
                        required = (required_qualifiers(packet, clause.claim_refs, clause.item_ids, company)
                            if qualifier_requirements is None else
                            qualifier_requirements(clause.claim_refs, clause.item_ids, company))
                    else:
                        required = {q.qualifier_id for q in qualifiers.values() if q.applies_to_refs
                                    and set(q.applies_to_refs) & set(clause.claim_refs)}
                        required.update(q for pair in actual_pairs if pair in items for q in items[pair].qualifier_ids)
                    available_qualifiers = present | document_qualifiers if native else present
                    if not required <= set(clause.qualifier_ids) or not required <= available_qualifiers or any(q not in qualifiers for q in clause.qualifier_ids):
                        errors.append(place + ('：AI正文遗漏本命题适用的局部或共享边界' if native else '：重要限定未与命题绑定并邻接'))
                    for q in required & present if not native else ():
                        if not any(not any(s.kind == 'PROSE' for s in segments[min(index, pos) + 1:max(index, pos)]) for pos in positions[q]):
                            errors.append(place + '：限定被其他主张隔开')
                    relevant_relations = [r.model_dump(mode='json') for r in packet.relations if r.judgment_ref in clause.claim_refs]
                    raw = {k: r for k, r in reached.items() if r.ref.kind in {'EVIDENCE', 'OBSERVATION', 'CALCULATION'}}
                    for relation in packet.relations:
                        if relation.judgment_ref in clause.claim_refs and relation.relation != 'IRRELEVANT':
                            raw.update({k: r for k, r in closure((relation.source_ref,), effective).items()
                                        if r.ref.kind in {'EVIDENCE', 'OBSERVATION', 'CALCULATION'}})
                    review.append({'place': place, 'text': span, 'company_id': company, 'item_ids': clause.item_ids,
                        'claims': [r.model_dump(mode='json') for r in claims],
                        'raw_basis': [raw[k].model_dump(mode='json') for k in sorted(raw)],
                        'relations': relevant_relations, 'qualifier_ids': clause.qualifier_ids,
                        'number_slots': [s.model_dump(mode='json') for s in slots.values() if ref_key(s.record_ref) in reached],
                        'review_required': ['含义相关性', '归属与确定性', '指标称呼', '反向依据', '表达是否直接回答问题']})
                if any(i not in covered and re.match(r'[\w\u4e00-\u9fff]', ch) for i, ch in enumerate(segment.text)):
                    errors.append(place + '：主张文字存在未绑定子句')
        paragraph_items[paragraph.paragraph_id] = pairs
        paragraph_content_items[paragraph.paragraph_id] = content_pairs
    if complete:
        coverage = {(c.company_id, c.item_id): c for c in draft.coverage}
        if set(coverage) != set(items):
            errors.append('逐公司问项正文覆盖缺失/越界')
        for pair, row in coverage.items():
            if not any(pair in paragraph_items.get(p, set()) for p in row.paragraph_ids):
                errors.append('覆盖映射没有对应的实际内容或限定')
            outline = items.get(pair)
            if outline and outline.status == 'ANSWERED' and not any(pair in paragraph_content_items.get(p, set()) for p in row.paragraph_ids):
                errors.append('已回答问项不能只在正文放限定')
        if set(qualifiers) - used_qualifiers:
            errors.append('必需限定未全部保留')
    bundle = {'semantic_certification': False, 'semantic_review': 'NOT_INDEPENDENTLY_VERIFIED',
              'final_packet_sha256': identity.packet_sha256, 'clauses': review,
              'item_coverage': [c.model_dump(mode='json') for c in draft.coverage],
              'qualifiers': [q.model_dump(mode='json') for q in packet.qualifiers],
              'authored_boundaries': authored_review,
              'authoring_mode': draft.authoring_mode,
              'stop_detail': packet.stop_detail}
    return {'accepted': not errors, 'errors': list(dict.fromkeys(errors)),
            'semantic_review': 'NOT_INDEPENDENTLY_VERIFIED', 'review_samples': review, 'semantic_review_bundle': bundle}
