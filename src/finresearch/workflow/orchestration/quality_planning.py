"""Q2 protocol closure and ordered, bounded preparation; no second planner."""
from dataclasses import dataclass
import re
import unicodedata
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


QUESTION_TREE_PROMPT = """你是财务研究规划员。根据本次原问题、已确认范围和资料目录输出 QUESTION_TREE_V1 JSON。
逐一保留用户明确要求回答的原问、适用公司、期间、口径和限定条件。每个顶层问项绑定原问题的准确
Unicode 码点区间 [start,end) 和原文。把查证不足、引用和写作要求保留为执行或输出约束。
逐项核对 request_constraints 里的明确原问和限定。明确请求的原文应完整关联到问项，可以由多个问项
共同覆盖。区分必查报道及可选背景，按用户指定的合并口径规划。
按 tree_limits 控制节点、深度和证据条目。预算不足时合并重复核查、共享同一证据，不可省略原问；
如果仍无法完整规划，说明需要确认的范围。根节点深度为 1。
对根问题和每个新子问题作同一个判断。如果证据齐全后可以直接完成一个明确的核查，就停止拆分，
输出 LEAF、核查动作和所需证据 ID。同一主体、指标和原表的两期核对，若结果只需对同一组原值应用
已登记公式，在同一个叶节点绑定两期原值、需要的原表摘录和全部公式。分开列示结果不需要拆出子问。
只有不同判断需要独立证据或分析时才输出 SPLIT，
给出涵盖父问的子问题，并说明如何汇总子判断、缺少某个子判断时还可以回答什么。一直拆到每个叶节点可核查。
财务拆分应对应独立的判断维度。例如，营收与经营现金流的匹配可分别核查变动方向、有效同比及增速差、
两期现金流收入比的相对水平和变化。负基期或零基期导致同比不可算时保留方向和可算的比率。
区分时点存量和期间流量。没有用户或登记规则明确提供的阈值时，报告可比较的维度并保留定性判断。
核查公司归因时，分别规划报表事实、公司原话和用户要求的独立佐证，说明这些来源分别能支持什么结论。
当用户要求分开回答报表事实与公司解释，二者各自可核查时，分别列为独立问项，各自先查直接证据。
只需比较同一指标两期的方向时，直接绑定两个期间的同口径原值；不要为了归类额外引入其他指标。
仅当用户明确要求先读解释、遇到特定情况再补查时，把触发条件和补查目标写进解释叶的 check。
该叶先绑定用于识别原因的原文，未知的后续项目由分析据实发起补查，勿提前猜测或创建金额规则。
只有同一父问的几个直接观测子叶各自都足以完成同一判断时，才在 combine 填 direct_route_mode=ANY_COMPLETE_CHILD。
父问只需逐项列出子问题的独立结果时，在 combine 填 aggregation=COLLECT_FACTS。要比较、解释、归因或权衡时省略该字段。
每个子叶的必需证据须全部可映射。所有完整路线保留取材；仅部分路线完整时保留其他路线的缺口。
这类局部缺项本身不暂停任务。分子与分母、不同年度、分别必查的事项不拆成替代路线。
同一个宽泛关键词串不能同时验证多个归因。分别写清要核查的说法、主体和证据类型。
多公司问项的叶须点明适用公司，或从上层继承。跨公司比较须引用各方证据。已经核过的方向由父问汇总。
例如核查回款放缓，分别列同口径实际收款时间（DIRECT_OBSERVATION）、账龄变化（INDIRECT_INDICATOR）、
管理层原话（COMPANY_STATEMENT），分别绑定叶、检索目标与 evidence_role。只找到账龄时可报告账龄变化，
实际回款时间仍缺证，公司原话只能归属为公司解释。仅按本题需要选择这些证据。比较两个
同比时写清比较带符号的增速还是绝对变化幅度。两期报表比率支持比较，因果或更长期间需相应证据。
用户只说“增长质量”等宽泛目标时，在答案期望里写明本次采用的财务维度及范围；涉及多个合理口径且会影响判断时先澄清。
只在本次资料目录中存在合适定位时用 EXACT，并引用完整定位 ID。核对报告年度、取值年度、公司、表、
行列、口径及单位。若叶的核查步骤要求直接查看报表表头、单位、列标题或原文，除数值证据外，
给该叶另挂 TEXT_EVIDENCE。指标定位能追溯原表，但不会把原文范围交付给叶。原表文本用
SEARCH / FILING_TABLE 指明报告年度、表名和目标项目。仅需给数值和出处定位的叶可沿用指标定位。
分产品营收按 TEXT_EVIDENCE 的 FILING_TABLE 搜索“营业收入构成 分产品”，取原表分组及金额列。
相邻两年可先核查同份年报的本期和上期列，除非用户指定分别核对原年报。别把分产品明细当作合并利润表项目。
其他未登记指标的报表金额使用 REPORTED_AMOUNT 和 FILING_TABLE。填写 table_target 的正式报表类别及
目标行名，并给出取值年度和口径。检索词负责寻找候选，报表与行名用于后续审阅核对。
新闻目标写可接受的发布时间窗、内容及元数据，例如标题、发布主体、原文地址、出处和引句；只给截止日时省略起日。
用户明确要求的证据标记 mandatory；可作补充的证据保留为可选。目录只是查证起点，不能保证实物已取得。
必需来源缺失或显式替代组的所有路线均不完整时，保留缺口，等待来源处理。可选证据缺失不暂停任务。
必需报道无通路时，仅在程序确认同一公司有独立的本地报表金额叶后，可单独审阅并取得该项材料；报道及整题分析仍待处理。
when_incomplete 应说明尚待查证的事项和已有证据能支持的判断。普通回复不能登记来源或解除暂停。
继续的方式限于程序提供的恢复动作；不要让用户提交当前入口不能处理的文件、链接或授权。
计算使用目录登记的槽和公式，按槽的输入顺序引用证据 ID。同一原始证据可供多个叶节点或公式复用。
只输出规划内容。不要提供事实数值、猜测原因、发明来源或声明已取得证据。
缺少必须由用户确认的范围时，保留澄清问题，树与证据表留空。父模板和 C2 由独立审阅确认。
示例仅说明格式。本次回复只能使用当前任务消息中的资料目录。
"""


def planning_tree_limits(inputs):
    from finresearch.contracts.planning_tree import PlanningComplexityLimits
    return PlanningComplexityLimits.model_validate(inputs.protocol.get("question_tree_limits", {}))


def _single_annual_table_location(packet, catalog, inputs):
    """Use the short example only for a fully specified, uniquely mapped table value."""
    request = packet.draft.request
    scope = packet.resolved_scope
    if (request.explicit_scope != scope or catalog.scope != scope or len(scope.companies) != 1
            or packet.clarification_answers or inputs.public_filing_policy is not None
            or len(catalog.documents) != 1):
        return None
    document, = catalog.documents
    company, = scope.companies
    year = document.reporting_year
    if (document.company_id != company or document.document_type != "ANNUAL_REPORT_FULL"
            or year not in scope.fiscal_years or document.published_on > scope.as_of):
        return None

    # Allowed years include the comparison year. The question itself must name
    # just the report year and ask for one catalogued row.
    question = unicodedata.normalize("NFKC", request.question).strip()
    names = (company, *catalog.company_aliases.get(company, ()))
    subject = "|".join(re.escape(unicodedata.normalize("NFKC", name)) for name in names)
    matches = []
    for location in catalog.metric_locations:
        if ((location.document_id, location.company_id, location.reporting_year, location.fiscal_year)
                != (document.document_id, company, year, year) or location.column_index != 0):
            continue
        table = re.escape(unicodedata.normalize("NFKC", location.table))
        row = re.escape(unicodedata.normalize("NFKC", location.row_prefix))
        pattern = (rf"(?:请问\s*)?(?:{subject})\s*[，,]?\s*{year}\s*(?:年报|年(?:度|年度)报告)\s*"
                   rf"(?:中(?:的)?|的)?\s*{table}\s*(?:中(?:的)?|的|里(?:的)?)?\s*{row}\s*"
                   r"(?:是|为|金额是)?多少元?[?。]?")
        if re.fullmatch(pattern, question, flags=re.IGNORECASE):
            matches.append(location)
    return matches[0] if len(matches) == 1 else None


def _planning_example(packet, catalog, inputs):
    from finresearch.contracts.planning_tree import PlanningTreeProposal
    from finresearch.contracts.research_v2 import PlanningRequest
    from finresearch.workflow.orchestration.unified_inputs import TREE_PLANNING_EXAMPLE
    from finresearch.storage.research_store_v2 import encoded

    location = _single_annual_table_location(packet, catalog, inputs)
    if location is not None:
        return "\n单表单值示例（仅演示树和取材；仍按完整 schema 输出）：\n" + encoded({
            "question_trees": [{"answer_item_id": "item", "root_id": "q", "nodes": [{
                "id": "q", "kind": "LEAF", "question": f"该年度{location.row_prefix}是多少？",
                "reason": "当前已登记的合并原表有唯一定位。", "check": "核对原表报告年度、本年度列及单位。",
                "evidence_ids": ["d"],
            }]}],
            "evidence_needs": [{"id": "d", "kind": "METRIC", "company_id": location.company_id,
                "fiscal_year": location.fiscal_year, "metric_id": location.metric_id,
                "statement_scope": location.statement_scope, "unit": location.unit,
                "mandatory": True, "purpose": "核对金额与出处。",
                "source_target": {"mode": "EXACT", "locator_id": location.locator_id}}],
        })

    if TREE_PLANNING_EXAMPLE not in inputs.lock:
        return ""
    example = inputs.read(TREE_PLANNING_EXAMPLE)
    positive = example["scenarios"]["news_optional"]
    request = PlanningRequest.model_validate(positive["request"])
    proposal = PlanningTreeProposal.model_validate(positive["planner_response"])
    proposal.validate_request(request, request.explicit_scope, 1)
    example_catalog = example["source_catalog"]
    return ("\n完整双问示例（展示整棵树和取材关系；示例目录简列可由文件和年度定位的重复字段。"
            "本次输出仍须按完整 schema 填写）：\n" + encoded({
        "original_question": request.question,
        "example_catalog": {**example_catalog, "locators": [
            {k: v for k, v in loc.items() if k not in {"company_id", "reporting_year", "column", "row_line"}}
            for loc in example_catalog["locators"]
        ]},
        "response": proposal.model_dump(mode="json", exclude_defaults=True),
    }))


def planning_tree_messages(packet, inputs):
    """Build the one-call tree planning message and its exact output schema."""
    from finresearch.contracts.planning_tree import PLANNING_EXECUTION_POLICY, PlanningTreeProposal, explicit_request_constraints
    from finresearch.storage.research_store_v2 import encoded

    catalog = inputs.planning_catalog(packet.resolved_scope)
    schema = PlanningTreeProposal.model_json_schema()
    question = packet.draft.request.question
    messages = [
        {"role": "system", "content": QUESTION_TREE_PROMPT + _planning_example(packet, catalog, inputs)
            + "\n输出 JSON Schema：\n" + encoded(schema)},
        {"role": "user", "content": encoded({
            "planning_packet": packet.model_dump(mode="json"),
            "question_span_candidates": question_span_candidates(question),
            "whole_question_span": {"start": 0, "end": len(question), "text": question},
            "request_constraints": explicit_request_constraints(question),
            "source_catalog": catalog.model_dump(mode="json"),
            "source_catalog_sha256": catalog.digest,
            "tree_limits": planning_tree_limits(inputs).model_dump(mode="json"),
            "parent_template_kinds": sorted(kind for kind in inputs.protocol["question_calculation_slots"]
                                            if kind != "SINGLE_VALUE"),
            "external_news_lookup_available": PLANNING_EXECUTION_POLICY.external_news_lookup_available,
            "execution_policy": PLANNING_EXECUTION_POLICY.model_dump(mode="json"),
        })},
    ]
    return schema, messages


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


def item_question(question, item, *, single):
    """A shortcut in one clause must not change another item's obligations."""
    if single:
        return question
    if not isinstance(item, dict):
        item = item.model_dump()
    return ' '.join(question[s['start']:s['end']] for s in item.get('question_spans', ())
                    if question[s['start']:s['end']] == s['text'])


def direction_only(question, pair):
    """An explicit two-period comparison of one metric needs no unrelated ratios."""
    return (len(pair) == 2 and all(n['kind'] == 'METRIC' and n['mandatory'] for n in pair)
            and pair[0]['metric_id'] == pair[1]['metric_id'] and pair[0]['fiscal_year'] != pair[1]['fiscal_year']
            and (bool(re.search(r'(?:只|仅)(?:需要|需|要)?(?:判断|比较|核对|看)(?:变动|变化|增减)?方向', question))
                 or (bool(re.search(r'(?:是否|能否)(?:直接)?(?:可比|比较)|口径是否一致', question))
                     and not re.search(r'增速|同比|增长率|增幅|增长多少|变化多少|差额|比率|占比', question))))


def expand_quality_needs(spec, raw_needs, protocol, *, parent_templates=None, unmapped_background_parents=(),
                         unqueried_disclosures=()):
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
            if requirement.kind == 'SINGLE_VALUE':
                # A shared lookup may lack a mapping for this company. The tree
                # review verifies its exact missing binding before execution.
                if (parent_templates is not None and not selected
                        and any(i.parent_requirement_id == requirement.requirement_id
                                and company in i.company_ids and len(i.company_ids) > 1 for i in items.values())):
                    continue
                if len(selected) != 1 or selected[0].kind != 'METRIC' or not selected[0].mandatory:
                    raise ValueError('单值模板只能绑定一项明确的必需指标与取值年度')
                continue
            legacy = []
            first = None
            if requirement.kind == 'DISCLOSURE_CONTEXT':
                first = next((n for n in selected if n.kind == 'TEXT_EVIDENCE'), None)
                if first is None:
                    group = [i for i in items.values() if i.parent_requirement_id == requirement.requirement_id
                             and company in i.company_ids]
                    if (parent_templates is not None and len(selected) == 2 and len(group) == 1
                            and direction_only(item_question(spec.request.question, group[0], single=len(items) == 1),
                                               [n.model_dump() for n in selected])):
                        continue
                    if (parent_templates is not None and not requirement.mandatory and not selected
                            and (company, requirement.requirement_id) in unmapped_background_parents):
                        continue
                    if parent_templates is not None and (company, requirement.requirement_id) in unqueried_disclosures:
                        continue
                    raise ValueError('披露问项缺少明确查询')
                fields = first.model_dump(exclude={'answer_item_ids', 'origin'})
                if parent_templates is not None:
                    # Only this automatic dependency view is parent-scoped;
                    # the original multi-parent request remains intact below.
                    fields['answer_requirement_ids'] = (requirement.requirement_id,)
                legacy.append(MaterialNeed.model_validate(fields))
            scope = FinancialScope(companies=(company,), as_of=spec.scope.as_of)
            bound = tuple(i.item_id for i in items.values()
                          if i.parent_requirement_id == requirement.requirement_id and company in i.company_ids)
            # Expand the template once. Item-selected formulas own their dependencies
            # independently, even when the executor can share the physical reads.
            defaults = expand_needs(scope, (requirement,), legacy, protocol)
            default_reads = {read_key(n) for n in defaults}
            for n in defaults:
                owners = first.answer_item_ids if parent_templates and first and n.local_id == first.local_id else bound
                base.append(MaterialNeedQuality(**n.model_dump(), answer_item_ids=owners, origin='BASE_PREPARATION'))
            if parent_templates is not None:
                for calc in selected:
                    if calc.kind != 'CALCULATION' or read_key(calc) in default_reads:
                        continue
                    owners = tuple(i for i in bound if i in calc.answer_item_ids)
                    for n in expand_needs(scope, (requirement,), legacy, protocol, extra_calculations=(calc,)):
                        if read_key(n) not in default_reads:
                            base.append(MaterialNeedQuality(**n.model_dump(), answer_item_ids=owners, origin='BASE_PREPARATION'))
    # Merge automatic dependencies only; original user needs retain independent
    # IDs and completion conditions, while the executor merges actual reads.
    by_key = {}
    for n in base:
        key = read_key(n)
        if key in by_key:
            old = by_key[key]
            by_key[key] = old.model_copy(update={'mandatory': old.mandatory or n.mandatory,
                'answer_requirement_ids': tuple(dict.fromkeys((*old.answer_requirement_ids, *n.answer_requirement_ids))),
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
