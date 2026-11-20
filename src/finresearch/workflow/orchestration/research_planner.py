"""U2a one structured planner call, deterministic checks and recoverable slots.

Only ReplayPlanner is executable while LIVE is disabled. Its interface consumes
the actual messages; it is an explicit transport fixture, not a keyword planner.
Invalid responses remain in U1 receipts and are never automatically repaired.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

from finresearch.contracts.metrics import stable_sha256
from finresearch.contracts.research_v2 import (FinancialScope, MaterialNeed, PlanProposal, PlanningPacket,
    PlanningRequest, TaskDraft, TaskSpecV2)
from finresearch.contracts.materials_v2 import AcceptedPlan, PlanningReply, PlanningState
from finresearch.storage.research_store_v2 import CommitConflict
from finresearch.storage.session_store import task_lock
from finresearch.workflow.orchestration.session_executor import atomic_artifact, json_text
from finresearch.workflow.orchestration.unified_inputs import UnifiedInputs
from finresearch.model.live_v2 import assert_role_client, invoke_role, model_identity

PLANNER_PROMPT = """你是封闭范围的财务研究规划员。阅读原问题、用户澄清、已登记公司、协议和来源覆盖，
用PlanProposal JSON表达确认目标、回答要求和首轮资料需求。规划不能替代研究分析。
不要生成财务数值、经营原因、投资建议或未知公司/字段/公式/外部URL。
回答要求从FULL_COMPARISON、REVENUE_CHANGE、CASH_MATCHING、RECEIVABLE_RELATION、DISCLOSURE_CONTEXT选择，
但必须依据用户问题决定要求，而非默认全量比较。每项资料说明用途、完成条件和优先理由，关联回答要求。
缺少范围或目标信息时提出澄清问题，不自行补齐。范围与程序传入resolved_scope一致。
程序补齐已登记计算依赖，不要自行计算。披露原文是公司自述，不是独立因果证明。
资料参数互斥：METRIC只填metric_id且必须逐财年指定2023或2024；CALCULATION只填formula_id和calculation_slot，metric_id/query/locator_ref必须省略或null。
建议只选择回答要求并增加必要的文本查询，指标和计算由程序依照registered_protocol自动补齐。
三项文本上限包含程序补齐的背景/现金流/应收查询；实际依赖见auto_text_dependencies_by_requirement_kind（包括DISCLOSURE_CONTEXT的背景读取）。
上述程序文本依赖的fiscal_year固定为2024。若重用，须同时使用同一公司、fiscal_year=2024和完全相同query才会合并。
同一公司完全相同的查询会合并；请重用上述已有查询并关联回答要求，剩余名额用于额外核查，不能另写同义重复查询占据名额。
非原问题必要的回答要求不要扩展成强制范围；例如检验收入与现金关系无需额外增加应收要求，用反向证据需求检验即可。
首轮最多三项文本读取；额外待核查方向放在目标及回答要求描述中，首轮分析再提出具体补查。规划不能把所有研究方向一次塞入首轮。
每家公司最多三项不同文本查询；输出仅为JSON对象，不含Markdown。"""

DEPENDENCY_TEXT_QUERIES = {'company_business_background':'主营业务 主要产品',
    'cash_explanation':'经营活动现金流量净额 变动 原因','receivable_risk_disclosure':'应收账款 回款 风险'}


@dataclass
class ReplayPlanner:
    """Explicit offline response transport. No credentials/network client accepted."""
    response: str
    calls: list = field(default_factory=list)

    def send(self, messages):
        self.calls.append(messages)
        return self.response


def precheck(request: PlanningRequest, inputs: UnifiedInputs):
    """Parse unambiguous slots only; never choose analysis requirements by keywords."""
    question = request.question
    allowed = set(inputs.protocol["companies"])
    codes = set(re.findall(r"(?<!\d)\d{6}\.(?:SZ|SH|BJ)(?![A-Za-z])", question.upper()))
    if codes - allowed:
        return "REJECTED", None, ("公司超出首版已登记范围；请建立新的受支持任务",)
    companies = set(codes)
    for company, aliases in inputs.configs["ranking"]["aliases"].items():
        if any(re.search(re.escape(alias), question, re.I) for alias in aliases):
            companies.add(company)
    ambiguous_companies = len(companies) > 1 and any(term in question.lower() for term in
        ("不含", "不包括", "不考虑", "排除", "除外", "不是", "而非", "只分析", "仅分析", "excluding", "instead of", "not "))
    date_pattern = r"(?:20\d{2})[-年/.]\d{1,2}[-月/.]\d{1,2}日?"
    # Accounting endpoints and publication dates are not the information cutoff.
    all_dates = re.findall(date_pattern, question)
    dates = re.findall(r"(?:截至|截止(?:至|日)?|as[_ -]?of)[\s:：]*(" + date_pattern + r")", question, re.I)
    normalized = []
    import pandas as pd
    for value in dates:
        normalized.append(pd.Timestamp(re.sub(r"[年/月.]", "-", value.rstrip("日"))))
    if any(d != pd.Timestamp(inputs.protocol["as_of"]) for d in normalized):
        return "REJECTED", None, ("截止日超出首版已登记范围2025-04-30",)
    period_text = question
    for value in all_dates:
        period_text = period_text.replace(value, "")
    years = set(map(int, re.findall(r"(?<!\d)(20\d{2})(?!\d)", period_text)))
    if years - set(inputs.protocol["fiscal_years"]):
        return "REJECTED", None, ("财年超出首版2023—2024范围",)
    if request.explicit_scope is not None:
        if companies and not ambiguous_companies and companies != set(request.explicit_scope.companies):
            return "REPLAN_REQUIRED", None, ("问题中的公司与显式范围冲突，请修正原请求后派生任务",)
        return "READY", request.explicit_scope, ()
    questions = []
    if not companies:
        questions.append("请明确选择已登记公司：北方华创、拓荆科技、盛美上海")
    elif ambiguous_companies:
        questions.append("问题涉及公司排除/选择语义，请明确最终研究公司；程序不猜测该语义")
    if years != {2023, 2024}:
        questions.append("请确认财年为2023、2024")
    if not normalized:
        questions.append("请确认信息截止日为2025-04-30")
    if questions:
        return "PRE_INPUT", None, tuple(questions)
    scope = FinancialScope(companies=tuple(c for c in inputs.protocol["companies"] if c in companies), as_of=normalized[0])
    return "READY", scope, ()


def expand_needs(scope, requirements, needs, protocol, *, extra_calculations=()):
    """Registered dependency closure; the model selects requirements and text intent.

Identical executable requests merge, retaining all requirements and reasons.
This is a compiler over protocol declarations, not another financial algorithm.
"""
    by_key = {}
    reasons_by_key = {}
    req_ids = {r.requirement_id for r in requirements}
    def add(need):
        if need.company_id not in scope.companies or not need.answer_requirement_ids or not set(need.answer_requirement_ids) <= req_ids:
            raise ValueError("首轮需求引用未知公司或回答要求")
        if need.kind not in {"METRIC", "CALCULATION", "BACKGROUND", "TEXT_EVIDENCE"} or need.target_refs:
            raise ValueError("首轮不得提出历史引用或未开放工具")
        key = (need.company_id, need.kind if need.kind not in {"BACKGROUND", "TEXT_EVIDENCE"} else "TEXT",
               need.metric_id, need.fiscal_year, need.calculation_slot, " ".join((need.query or "").split()))
        previous = by_key.get(key)
        if previous:
            data = previous.model_dump()
            for field_name in ("purpose", "completion_condition", "priority_reason"):
                reasons_by_key[key][field_name].setdefault(getattr(need, field_name), None)
                data[field_name] = "；".join(reasons_by_key[key][field_name])
            data["answer_requirement_ids"] = tuple(sorted(set(previous.answer_requirement_ids + need.answer_requirement_ids)))
            data["mandatory"] = previous.mandatory or need.mandatory
            by_key[key] = MaterialNeed.model_validate(data)
        else:
            by_key[key] = need
            reasons_by_key[key] = {f: {getattr(need,f):None} for f in ('purpose','completion_condition','priority_reason')}
    for need in needs:
        add(need)
    slots = protocol["calculation_slots_per_company"]
    def required(company, requirement, *, metric=None, year=None, slot=None, query=None, mandatory=None):
        arguments = {"kind": "METRIC", "metric_id": metric, "fiscal_year": year} if metric else (
            {"kind": "CALCULATION", "calculation_slot": slot, "formula_id": slots[slot]["formula"]} if slot else
            {"kind": "BACKGROUND" if query == "主营业务 主要产品" else "TEXT_EVIDENCE", "query": query, "fiscal_year": 2024})
        identifier = "dep-" + stable_sha256({"company": company, "req": requirement.requirement_id, **arguments})[:20]
        add(MaterialNeed(local_id=identifier, company_id=company, **arguments,
            purpose=f"满足回答要求：{requirement.description}", answer_requirement_ids=(requirement.requirement_id,),
            mandatory=requirement.mandatory if mandatory is None else mandatory,
            completion_condition="读取登记来源并核验身份/期间/单位；资料足够性由后续分析评价",
            priority_reason="冻结协议声明的回答依赖，避免遗漏必要输入"))
    def closure(company, req, slot, stack=(), *, mandatory=None):
        if slot in stack:
            raise ValueError("协议计算依赖成环")
        required(company, req, slot=slot, mandatory=mandatory)
        for arg in slots[slot]["inputs"]:
            if arg in slots:
                closure(company, req, arg, (*stack, slot), mandatory=mandatory)
            else:
                metric, year = arg.rsplit("_", 1)
                required(company, req, metric=metric, year=int(year), mandatory=mandatory)
    for req in requirements:
        for company in scope.companies:
            for slot in protocol["question_calculation_slots"][req.kind]:
                closure(company, req, slot)
            for dependency in protocol["question_dependencies"][req.kind]:
                if dependency in {"revenue", "operating_cash_flow_net", "accounts_receivable"}:
                    for year in scope.fiscal_years:
                        required(company, req, metric=dependency, year=year)
                elif dependency != "registered_text_evidence":
                    query = DEPENDENCY_TEXT_QUERIES[dependency]
                    required(company, req, query=query)
    # Extra model-selected calculations also need the identical registered closure.
    for need in tuple(by_key.values()):
        if need.kind == "CALCULATION":
            for req in requirements:
                if req.requirement_id in need.answer_requirement_ids:
                    closure(need.company_id, req, need.calculation_slot)
    # Explicit reviewed-quality requests share this same formula closure.
    # Their optionality must not silently inherit the parent's mandatory flag.
    for need in extra_calculations:
        if (need.kind != 'CALCULATION' or need.company_id not in scope.companies
                or need.calculation_slot not in slots
                or not set(need.answer_requirement_ids) & req_ids):
            raise ValueError('Reviewed calculation closure is outside the current scope')
        for req in requirements:
            if req.requirement_id in need.answer_requirement_ids:
                closure(need.company_id, req, need.calculation_slot, mandatory=need.mandatory)
    result = tuple(by_key.values())
    if len(result) > 51 or any(sum(n.company_id == c and n.kind in {"BACKGROUND", "TEXT_EVIDENCE"} for n in result) > 3 for c in scope.companies):
        raise ValueError("首轮需求超过封闭协议预算：18指标+24计算+每公司3文本=51")
    if any(r.kind == "DISCLOSURE_CONTEXT" and not any(n.kind == "TEXT_EVIDENCE" and r.requirement_id in n.answer_requirement_ids for n in result) for r in requirements):
        raise ValueError("披露问题需要规划员提供针对原问题的文本查询")
    return result


class ResearchPlanner:
    def __init__(self, session, inputs: UnifiedInputs, *, requirements=None):
        self.session, self.inputs = session, inputs
        from finresearch.workflow.orchestration.unified_inputs import REVIEWED_CONTEXT_PROFILE
        candidate = getattr(inputs, 'context_profile', None) == REVIEWED_CONTEXT_PROFILE
        if candidate != (requirements is not None):
            raise ValueError('Reviewed planning requires its explicit requirement authority; legacy planning cannot mix it')
        if requirements is not None and (requirements.session is not session or requirements.inputs is not inputs):
            raise ValueError('Planning and requirement authority must use the same session and inputs')
        self.requirements = requirements

    def start(self, request: PlanningRequest):
        self.session.codec.require_stage('PLANNER', live=self.session.runtime.live_enabled)
        request = PlanningRequest.model_validate(request)
        self.inputs.validate()
        phase, scope, questions = precheck(request, self.inputs)
        with task_lock(self.session.lock_path):
            self.inputs.validate()
            try:
                task = self.session.store.task()
            except ValueError:
                task = None
            if task is not None:
                draft = TaskDraft.model_validate(task["manifest"]["draft"])
                if draft.request != request or task["manifest"]["input_lock"] != self.inputs.lock:
                    raise CommitConflict("已有不同请求/来源锁；必须建立新任务")
                self.session._check_inputs(allow_planning=True)
            else:
                self.session.store.create_task(TaskDraft(request=request, scope=scope, clarification_questions=questions),
                    self.inputs.lock, stable_sha256(self.session.runtime.model_dump(mode="json")))
            state = self.session.store.planning()
            if state is None:
                state = self.session.codec.planning_state(phase=phase, resolved_scope=scope, goal_version=1, questions=questions)
                self.session.store.save_planning(state, expected_digest=None)
            return state

    def reply(self, reply: PlanningReply):
        reply = PlanningReply.model_validate(reply)
        with task_lock(self.session.lock_path):
            self.session._check_inputs(allow_planning=True)
            state = self.session.store.planning()
            old = self.session.store.planning_reply_digest(reply.reply_id)
            if old is not None:
                if old != stable_sha256(reply.model_dump(mode="json")):
                    raise CommitConflict("重复回答ID内容冲突")
                return state
            draft = TaskDraft.model_validate(self.session.store.task()["manifest"]["draft"])
            if reply.request_id != draft.request.request_id or reply.expected_goal_version != state.goal_version or reply.expected_state_sha256 != state.digest:
                raise CommitConflict("澄清目标或状态已过期")
            if state.phase not in {"PRE_INPUT", "POST_INPUT"}:
                raise CommitConflict("当前阶段不接受填槽；目标变更需派生任务")
            scope = reply.scope or state.resolved_scope
            if scope is None or draft.scope is not None and draft.scope != scope or draft.request.explicit_scope is not None and draft.request.explicit_scope != scope:
                raise ValueError("缺少合法范围或更改已确认范围")
            if state.phase == "PRE_INPUT":
                # Even an incomplete question can explicitly name a company.
                # Filling missing dates must not silently replace that company.
                check_phase, _, _ = precheck(draft.request.model_copy(update={"explicit_scope": scope}), self.inputs)
                if check_phase != "READY":
                    raise CommitConflict("填槽改变原问题的明确范围；请修正请求并派生任务")
                new = self.session.codec.planning_state(phase="READY", goal_version=state.goal_version, resolved_scope=scope, answers=(*state.answers, *reply.answers))
            else:
                proposal = state.proposal
                if reply.confirm_proposal_sha256 != stable_sha256(proposal.model_dump(mode="json")):
                    raise CommitConflict("须明确确认原规划；修改目标需派生任务")
                new = self._accept(proposal, scope, (*state.answers, *reply.answers), confirmed=True)
            self.session.store.save_planning(new, expected_digest=state.digest, reply=reply)
            return new

    def prepare(self):
        """Freeze messages before any call; usable by an offline message interface.

        No receipt, send intent or budget reservation is created here. Repeated
        preparation retains the original packet identity and actual messages.
        """
        self.session.codec.require_stage('PLANNER', live=self.session.runtime.live_enabled)
        self.inputs.validate()
        self.session._check_inputs(allow_planning=True)
        if self.requirements is not None:
            self.requirements.check_initialized()
        state = self.session.store.planning()
        if state.phase != "READY":
            return state, None, None
        draft = TaskDraft.model_validate(self.session.store.task()["manifest"]["draft"])
        work_id = f"planner-goal-{draft.goal_version}"
        packet = PlanningPacket(draft=draft, work_item_id=work_id, registered_companies=tuple(self.inputs.protocol["companies"]),
            protocol_sha256=self.inputs.protocol_sha256, source_snapshot_id=self.inputs.snapshot_id,
            source_snapshot_sha256=self.inputs.snapshot_sha256, capabilities_sha256=self.inputs.capabilities_sha256,
            capabilities=self.inputs.capabilities, source_coverage=self.inputs.coverage, limitations=tuple(self.inputs.protocol["limits"]),
            resolved_scope=state.resolved_scope, clarification_answers=state.answers)
        from finresearch.workflow.orchestration.quality_planning import QUALITY_PLANNER_PROMPT
        schema = self.session.codec.plan_proposal.model_json_schema()
        if self.session.codec.quality:
            from finresearch.workflow.orchestration.quality_planning import planner_wire_schema, question_span_candidates
            schema = planner_wire_schema(schema)
        prompt = QUALITY_PLANNER_PROMPT if self.session.codec.quality else PLANNER_PROMPT
        if self.requirements is not None:
            prompt += '\n父要求kind是规划建议；后端确认逐公司父模板后才冻结计划和展开准备依赖。不要自行声明审阅权威。'
        messages = [{"role": "system", "content": prompt + "\n输出schema:\n" + json_text(schema)},
                    {"role": "user", "content": json_text({"planning_packet": packet.model_dump(mode="json"), "registered_protocol": self.inputs.protocol,
                        **({'question_span_candidates':question_span_candidates(draft.request.question),
                            'whole_question_span':{'start':0,'end':len(draft.request.question),'text':draft.request.question}}
                            if self.session.codec.quality else {}),
                        'auto_text_dependencies_by_requirement_kind': {kind:[{'fiscal_year':2024,'query':DEPENDENCY_TEXT_QUERIES[d]} for d in deps if d in DEPENDENCY_TEXT_QUERIES]
                            for kind,deps in self.inputs.protocol['question_dependencies'].items()}})}]
        if self.requirements is not None:
            from finresearch.workflow.projection.context_role_view import compact_role_messages
            messages = compact_role_messages(messages, 'PLANNER', None)
        # Hash and persist the actual full messages, including schema and original question.
        prompt_hash = stable_sha256(messages)
        atomic_artifact(self.session.directory / "planner_messages" / f"{prompt_hash}.json", json_text(messages))
        self.session.register_packet(packet, prompt_sha256=prompt_hash, schema_sha256=stable_sha256(schema),
            model_config_sha256=stable_sha256(model_identity(self.session,{"transport": "ReplayPlanner", "attempts": 1, "mode": "OFFLINE_FIXTURE"})),
            interpretation_sha256=stable_sha256({"planner_validation": 'context-planner-templates-1' if self.requirements is not None
                else "q2-1.0-quality" if self.session.codec.quality else "u2a-1.0", "protocol": self.inputs.protocol_sha256}))
        return state, work_id, messages

    def plan(self, client: ReplayPlanner):
        assert_role_client(self.session,client,ReplayPlanner,'PLANNER')
        state, work_id, messages = self.prepare()
        if work_id is None:
            return state
        receipt = invoke_role(self.session,work_id,client,messages)
        errors = []
        batch_failure = None
        try:
            proposal = self.session.codec.plan_proposal.model_validate_json(receipt["response"]["raw_text"])
            new = self._accept(proposal, state.resolved_scope, state.answers)
        except (ValueError, KeyError, TypeError) as exc:
            batch_failure = 'JSON_SCHEMA' if isinstance(exc, (json.JSONDecodeError,)) or hasattr(exc, 'errors') else 'PLANNING_CONTRACT'
            if hasattr(exc, 'errors'):
                errors = [{'location':list(e['loc']), 'type':e['type'], 'message':e['msg']} for e in exc.errors(include_input=False, include_context=False)]
            else:
                errors = [{'type':type(exc).__name__, 'message':str(exc)}]
            new = self.session.codec.planning_state(phase="INVALID", goal_version=state.goal_version, resolved_scope=state.resolved_scope,
                answers=state.answers, reason=f"结构/范围/依赖校验失败：{type(exc).__name__}；原始回执已保存，禁止自动修复调用")
        validation = {'work_item_id':work_id, 'packet_sha256':receipt['identity']['packet_sha256'],
                      'receipt_sha256':stable_sha256(receipt), 'phase':new.phase,
                      'accepted':new.phase=='ACCEPTED', 'errors':errors, 'planning_state':new.model_dump(mode='json')}
        atomic_artifact(self.session.directory / 'planner_validation' / f'{stable_sha256(validation)}.json', json_text(validation))
        with task_lock(self.session.lock_path):
            self.session._check_inputs(allow_planning=True)
            self.session.store.save_planning(new, expected_digest=state.digest)
        from finresearch.workflow.experiments.experiment_calls import record_batch_result
        record_batch_result(self.session, work_id, batch_failure)
        return new

    def _accept(self, proposal, scope, answers, *, confirmed=False):
        draft = TaskDraft.model_validate(self.session.store.task()["manifest"]["draft"])
        if proposal.input_goal_version != draft.goal_version:
            raise ValueError("规划目标版本过期")
        if proposal.scope is not None and proposal.scope != scope:
            raise ValueError("规划建议改变已确认范围")
        if not proposal.goal or len(proposal.goal.strip()) < 2 or not proposal.answer_requirements:
            return self.session.codec.planning_state(phase="REPLAN_REQUIRED", goal_version=draft.goal_version, resolved_scope=scope,
                proposal=proposal, answers=answers, questions=proposal.clarification_questions,
                reason="缺少可冻结目标；回答后派生新请求，重新规划预算不得隐式追加")
        if (proposal.clarification_questions or proposal.scope is None) and not confirmed:
            return self.session.codec.planning_state(phase="POST_INPUT", goal_version=draft.goal_version, resolved_scope=scope,
                proposal=proposal, questions=proposal.clarification_questions or ("请确认规划范围和目标",), answers=answers)
        spec = self.candidate_spec(proposal, scope)
        planned = ()
        if self.requirements is not None:
            from finresearch.workflow.orchestration.quality_planning import validate_quality_needs
            validate_quality_needs(spec, proposal.needs)
            review = self.requirements.parent_templates(spec, proposal)
            if review is None:
                return self.session.codec.planning_state(phase='POST_INPUT', goal_version=draft.goal_version,
                    resolved_scope=scope, proposal=proposal, answers=answers,
                    questions=('请由可信后端确认全部适用公司及父要求的版本化模板',),
                    reason='PARENT_TEMPLATE_REVIEW_REQUIRED')
            state = self.session.store.planning()
            if state.digest != review.reviewed_state_sha256 or tuple(answers) != state.answers:
                raise CommitConflict('父模板冻结后不能改变审阅状态或用户约束；须派生任务')
            needs, planned = review.base_needs, review.planned_needs
        elif self.session.codec.quality:
            from finresearch.workflow.orchestration.quality_planning import expand_quality_needs
            needs, planned = expand_quality_needs(spec, proposal.needs, self.inputs.protocol)
        else:
            needs = expand_needs(scope, spec.answer_requirements, proposal.needs, self.inputs.protocol)
        accepted = self.session.codec.plan(spec=spec, needs=needs, proposal_sha256=stable_sha256(proposal.model_dump(mode="json")),
            planner_work_item_id=f"planner-goal-{draft.goal_version}",
            **({"planned_needs": planned} if self.session.codec.quality else {}))
        return self.session.codec.planning_state(phase="ACCEPTED", goal_version=draft.goal_version, resolved_scope=scope, answers=answers,
                             proposal=proposal, accepted=accepted)

    def candidate_spec(self, proposal, scope):
        """Deterministic preview, before acceptance and without material reads."""
        draft = TaskDraft.model_validate(self.session.store.task()['manifest']['draft'])
        return self.session.codec.spec(request=draft.request, scope=scope, goal_version=draft.goal_version,
            confirmed_goal=proposal.goal, answer_requirements=proposal.answer_requirements,
            protocol_sha256=self.inputs.protocol_sha256, source_snapshot_id=self.inputs.snapshot_id,
            source_snapshot_sha256=self.inputs.snapshot_sha256, capabilities_sha256=self.inputs.capabilities_sha256,
            **({'answer_items': proposal.answer_items} if self.session.codec.quality else {}))

    def review_templates(self, profiles, *, expected_state_sha256, after_template_freeze=None):
        """Trusted review, no new model call; a crash resumes the same freeze."""
        if self.requirements is None:
            raise ValueError('Legacy planner cannot register candidate parent templates')
        with task_lock(self.session.lock_path):
            self.session._check_inputs(allow_planning=True)
            state = self.session.store.planning()
            if state.phase == 'ACCEPTED':
                review = self.requirements.parent_templates(state.accepted.spec, state.proposal)
                if (review is None or review.reviewed_state_sha256 != expected_state_sha256
                        or self.requirements.sorted_profiles(profiles) != review.parent_profiles):
                    raise CommitConflict('已接受规划的模板审阅身份或内容不符')
                new = state
            else:
                if (state.phase != 'POST_INPUT' or state.reason != 'PARENT_TEMPLATE_REVIEW_REQUIRED'
                        or state.digest != expected_state_sha256):
                    raise CommitConflict('父模板审阅状态过期或仍有未回答的范围澄清')
                spec = self.candidate_spec(state.proposal, state.resolved_scope)
                self.requirements.freeze_parent_templates(spec, state.proposal, profiles, state.digest)
                if after_template_freeze is not None:
                    after_template_freeze()
                new = self._accept(state.proposal, state.resolved_scope, state.answers, confirmed=True)
                self.session.store.save_planning(new, expected_digest=state.digest)
        self.requirements.load(require_complete=False)
        return new

    def derived_request(self, request_id, question, scope=None):
        """Explicit new planning identity; never unfreeze the original task."""
        return PlanningRequest(request_id=request_id, question=question, explicit_scope=scope,
            parent_task_id=self.session.store.task()["manifest"]["task_id"])
