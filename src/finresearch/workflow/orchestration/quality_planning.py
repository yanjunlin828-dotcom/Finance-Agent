"""Q2 protocol closure and ordered, bounded preparation; no second planner."""
from dataclasses import dataclass
from finresearch.contracts.metrics import stable_sha256
from finresearch.contracts.research_v2 import FinancialScope, MaterialNeed
from finresearch.contracts.quality_v1 import MaterialNeedQuality

QUALITY_PLANNER_PROMPT = """你是封闭范围财务研究规划员，只输出PlanProposalQuality JSON。
逐问项必须覆盖原问题的主体核查问题及分别要求检查的附注；不能只列附注而遗漏开头的主体问题。
主体问项绑定对应原文跨度，明确用登记计算回答收入与经营现金流的关系；附注用于解释和检验。
“原文不足先补查”“区分公司解释和机制”“最终写文章/带引用/不提投资建议”是全流程约束，
保留到goal/答案期望与执行方式，不另建重复的研究问项或为它们单独规划判断卡。
研究问项围绕主体财务问题及各个明确附注，不把补查动作和文章输出再当一个财务问题。
输入已有明确公司、期间和截止日时，goal必须填写非空研究目标，不能省略或返回null；
goal概括用户要回答的问题，不包含新财务事实。clarification_questions仅用于真实缺少的信息。
每条needs同时填写answer_requirement_ids和answer_item_ids；前者必须包含所绑定问项的
parent_requirement_id。不要因为schema有默认空数组就省略这些关联。
按完整schema输出；不照抄不完整的字段示意。ID、kind、公司、期间和查询按本次原问题选择。
先阅读原问题和确认答案，不输出事实数值、原因或投资建议。父要求kind只选择问题需要的
登记协议；answer_items逐个表达明确问项，不把数个附注检查合并为一句宽泛目标。
answer_mode默认且通常必须为ANALYSIS：只要要求检查、比较、核查、检验或解释资料，
即使资料是附注或审计报告，也使用ANALYSIS并形成发现。BACKGROUND仅用于纯介绍背景，
且parent_requirement_id所对应父要求kind必须为DISCLOSURE_CONTEXT；不能将其他协议
（如CASH_MATCHING或RECEIVABLES）下的问项设为BACKGROUND。输出前核对这一跨字段约束。
EXPLICIT_USER_REQUEST绑定原问题Unicode码点[start,end)及完全一致text；必要依赖标记
NECESSARY_DEPENDENCY。问项只绑定实际适用公司，不默认复制到所有公司。
question_span_candidates提供程序按标点定位的原问题片段，whole_question_span提供全文范围；
可逐字复制适用范围，或选择更精确的真实子串。EXPLICIT_USER_REQUEST不能省略question_spans。
每个问项列answer_expectations；所有当前已知文本方向都在needs返回，关联父要求及问项，
保留逐需求的用途/完成条件/优先理由。指标和公式由登记协议补齐，不自行计算或发明字段。
资料类型的参数互斥：METRIC仅给metric_id和fiscal_year，query必须null；
CALCULATION仅给登记formula_id和calculation_slot，metric_id/query/locator_ref必须null；
TEXT_EVIDENCE/BACKGROUND仅给query，metric_id/formula_id/calculation_slot/locator_ref必须null。
不要给METRIC附加搜索词，已有登记协议会自动补齐计算依赖，无需重复生成这些需求。
BASE_PREPARATION：协议基础计算、背景和每公司最多三项文本；超出的已知方向为
PLANNED_PREPARATION，在首次分析前共享额外最多三批、每批两动作、合计六动作。
程序会按实际容量分配池；不要只在description留方向等待分析再发现，也不要承诺全读完。
明确用户顺序优先；缺少范围时澄清。公司自述与审计报告发言主体不同，两者不证明经营机制。
禁止未来记录引用、外部URL、未知公司/字段/公式。无需假设所有问题都有六个问项。
"""


def planner_wire_schema(schema):
    """Expose acceptance prerequisites in the model's output schema.

    Requires explicit goal/requirements/needs, while preserving null goals for
    genuine clarification requests. This does not fill missing model content or
    change stored proposals and legacy schemas.
    """
    import copy
    schema = copy.deepcopy(schema)
    schema['required'] = list(dict.fromkeys([*schema.get('required', []),
        'goal', 'answer_requirements', 'needs', 'clarification_questions']))
    schema.setdefault('allOf', []).append({
        'if': {'properties': {'clarification_questions': {'maxItems': 0}}},
        'then': {'properties': {'goal': {'type': 'string', 'minLength': 2},
            'answer_requirements': {'minItems': 1}}}})
    item = schema['$defs']['AnswerItem']
    item.setdefault('allOf', []).append({'if': {'required': ['origin'],
        'properties': {'origin': {'const': 'EXPLICIT_USER_REQUEST'}}},
        'then': {'required': ['question_spans'], 'properties': {'question_spans': {'minItems': 1}}}})
    schema['$defs']['MaterialNeedQuality'].setdefault('allOf', []).append({
        'properties': {'kind': {'enum': ['METRIC','CALCULATION','BACKGROUND','TEXT_EVIDENCE']},
            'origin': {'enum': ['BASE_PREPARATION','PLANNED_PREPARATION']},
            'target_refs': {'maxItems': 0}}})
    return material_need_wire_schema(schema)


def material_need_wire_schema(schema):
    """Mirror existing capability-argument constraints for quality model roles."""
    import copy
    from finresearch.contracts.research_v2 import SLOT_FORMULAS
    schema = copy.deepcopy(schema)
    need = schema['$defs']['MaterialNeedQuality']
    need['required'] = list(dict.fromkeys([*need.get('required', []),
        'answer_requirement_ids','answer_item_ids']))
    for field in ('answer_requirement_ids','answer_item_ids'):
        need['properties'][field]['minItems'] = 1
    expected = {'METRIC': 'metric_id', 'CALCULATION': 'formula_id',
        'BACKGROUND': 'query', 'TEXT_EVIDENCE': 'query', 'EXTEND_EXCERPT': 'locator_ref',
        'HUMAN_REVIEW': None, 'CLARIFICATION': None}
    for kind, arg in expected.items():
        properties = {field: {'not': {'type': 'null'}} if field == arg else {'type': 'null'}
            for field in ('metric_id', 'formula_id', 'query', 'locator_ref')}
        required = [arg] if arg else []
        properties['calculation_slot'] = {'not': {'type': 'null'}} if kind == 'CALCULATION' else {'type': 'null'}
        if kind == 'CALCULATION':
            required.append('calculation_slot')
        if kind == 'METRIC':
            required.append('fiscal_year')
            properties['fiscal_year'] = {'not': {'type': 'null'}}
        need.setdefault('allOf', []).append({'if': {'required': ['kind'],
            'properties': {'kind': {'const': kind}}},
            'then': {'required': required, 'properties': properties}})
    for slot, formula in SLOT_FORMULAS.items():
        need['allOf'].append({'if': {'required': ['kind','calculation_slot'],
            'properties': {'kind': {'const': 'CALCULATION'}, 'calculation_slot': {'const': slot}}},
            'then': {'properties': {'formula_id': {'const': formula}}}})
    return schema


def question_span_candidates(question):
    """Offer exact original-codepoint ranges, without interpreting the question."""
    import re
    return tuple({'start': m.start(), 'end': m.end(), 'text': m.group()}
        for m in re.finditer(r'[^，。；、\n]+[，。；、\n]?', question))


def read_key(n):
    return (n.company_id, 'TEXT' if n.kind in {'BACKGROUND', 'TEXT_EVIDENCE'} else n.kind,
            n.metric_id, n.fiscal_year or 2024, n.calculation_slot, ' '.join((n.query or '').split()))


@dataclass(frozen=True)
class _ReviewedRequirement:
    requirement_id: str
    description: str
    mandatory: bool
    kind: str


def validate_quality_needs(spec, raw_needs):
    """Validate model-owned bindings without choosing any parent template."""
    items = {i.item_id: i for i in spec.answer_items}
    parents = {r.requirement_id: r for r in spec.answer_requirements}
    originals = tuple(MaterialNeedQuality.model_validate(n) for n in raw_needs)
    if len({n.local_id for n in originals}) != len(originals):
        raise ValueError('规划需求ID重复')
    for n in originals:
        if (n.company_id not in spec.scope.companies or not set(n.answer_requirement_ids) <= set(parents)
                or not n.answer_item_ids or any(i not in items or n.company_id not in items[i].company_ids
                or items[i].parent_requirement_id not in n.answer_requirement_ids for i in n.answer_item_ids)):
            raise ValueError('规划需求缺少合法逐问项绑定')
        if n.target_refs or n.locator_ref or n.kind not in {'METRIC', 'CALCULATION', 'BACKGROUND', 'TEXT_EVIDENCE'}:
            raise ValueError('规划不得引用未发生分析或未开放工具')
        if n.origin == 'ANALYSIS_GAP':
            raise ValueError('规划不能冒充分析补查')
    return originals


def expand_quality_needs(spec, raw_needs, protocol, *, parent_templates=None):
    from finresearch.workflow.orchestration.research_planner import expand_needs
    items = {i.item_id: i for i in spec.answer_items}
    parents = {r.requirement_id: r for r in spec.answer_requirements}
    originals = validate_quality_needs(spec, raw_needs)
    if parent_templates is not None:
        expected = {(c, i.parent_requirement_id) for i in items.values()
                    for c in spec.scope.companies if c in i.company_ids}
        if (set(parent_templates) != expected
                or any(v not in protocol['question_calculation_slots'] for v in parent_templates.values())):
            raise ValueError('Reviewed parent templates must cover exactly the applicable company/parent pairs')
    base = []
    # Registered closure per actual applicable company, not all scope members.
    for company in spec.scope.companies:
        relevant = tuple(r for r in parents.values() if any(i.parent_requirement_id == r.requirement_id and company in i.company_ids for i in items.values()))
        for requirement in relevant:
            if parent_templates is not None:
                requirement = _ReviewedRequirement(requirement.requirement_id, requirement.description,
                    requirement.mandatory, parent_templates[company, requirement.requirement_id])
            selected = [n for n in originals if n.company_id == company and requirement.requirement_id in n.answer_requirement_ids]
            legacy = []
            if requirement.kind == 'DISCLOSURE_CONTEXT':
                first = next((n for n in selected if n.kind == 'TEXT_EVIDENCE'), None)
                if first is None:
                    raise ValueError('披露问项缺少明确查询')
                fields = first.model_dump(exclude={'answer_item_ids', 'origin'})
                if parent_templates is not None:
                    # Only this automatic dependency view is parent-scoped;
                    # the original multi-parent request remains intact below.
                    fields['answer_requirement_ids'] = (requirement.requirement_id,)
                legacy.append(MaterialNeed.model_validate(fields))
            closure = expand_needs(FinancialScope(companies=(company,), as_of=spec.scope.as_of),
                (requirement,), legacy, protocol,
                extra_calculations=tuple(n for n in selected if n.kind == 'CALCULATION')
                    if parent_templates is not None else ())
            for n in closure:
                bound = tuple(i.item_id for i in items.values() if i.parent_requirement_id == requirement.requirement_id and company in i.company_ids)
                base.append(MaterialNeedQuality(**n.model_dump(), answer_item_ids=bound, origin='BASE_PREPARATION'))
    # Merge automatic dependencies only; original user needs retain independent
    # IDs and completion conditions, while the executor merges actual reads.
    by_key = {}
    for n in base:
        key = read_key(n)
        if key in by_key:
            old = by_key[key]
            by_key[key] = old.model_copy(update={'answer_requirement_ids': tuple(dict.fromkeys((*old.answer_requirement_ids, *n.answer_requirement_ids))),
                'answer_item_ids': tuple(dict.fromkeys((*old.answer_item_ids, *n.answer_item_ids)))})
        else:
            by_key[key] = n
    base = list(by_key.values())
    planned = []
    # Frozen original-span ordering also respects explicit ordered clarification
    # when the model supplies that order. No semantic keyword query rewriting.
    for n in originals:
        key = read_key(n)
        auto = by_key.get(key)
        if auto:
            match = next(i for i, v in enumerate(base) if v.local_id == auto.local_id)
            base.pop(match)
            by_key.pop(key)
            n = n.model_copy(update={'answer_requirement_ids': tuple(dict.fromkeys((*n.answer_requirement_ids, *auto.answer_requirement_ids))),
                'answer_item_ids': tuple(dict.fromkeys((*n.answer_item_ids, *auto.answer_item_ids)))})
        keys = {read_key(v) for v in base}
        text_count = sum(k[0] == n.company_id and k[1] == 'TEXT' for k in keys)
        fits = n.kind not in {'BACKGROUND', 'TEXT_EVIDENCE'} or key in keys or text_count < 3
        if fits:
            base.append(n.model_copy(update={'origin': 'BASE_PREPARATION'}))
        else:
            planned.append(n.model_copy(update={'origin': 'PLANNED_PREPARATION'}))
    if len({read_key(n) for n in base}) > 51:
        raise ValueError('基础读取动作超过51')
    return tuple(base), tuple(planned)
