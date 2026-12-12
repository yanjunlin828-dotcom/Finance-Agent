"""U0 frozen contracts for the closed-scope UNIFIED_V2 workflow.

JSON dates convert to calendar-only pd.Timestamp at this boundary. Facts keep
the S2 validation/Decimal semantics; this module introduces no new formulas.
Model proposals use local IDs. Only the application may assign stable IDs,
register facts, verify references, compute packet hashes or accept a revision.
"""
from __future__ import annotations

from decimal import Decimal
from typing import Annotated, Literal

import pandas as pd
from pydantic import (BaseModel, BeforeValidator, ConfigDict, Field, JsonValue, PlainSerializer,
                      WithJsonSchema, model_validator)

from .metrics import CalculationResult, CalculationUnit, MetricObservation, stable_sha256


def calendar_date(value: object) -> pd.Timestamp:
    """Convert a serialized/legacy date to a timezone-free financial calendar day."""
    stamp = pd.Timestamp(value)
    if pd.isna(stamp) or stamp.tzinfo is not None or stamp != stamp.normalize():
        raise ValueError("日期必须为无时区的有效日历日期")
    return stamp


FinancialDate = Annotated[pd.Timestamp, BeforeValidator(calendar_date),
    PlainSerializer(lambda v: v.strftime("%Y-%m-%d"), return_type=str),
    WithJsonSchema({"type": "string", "format": "date"})]
Identifier = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,219}$")]
Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
Company = Literal["002371.SZ", "688072.SH", "688082.SH", "000001.SZ"]
Metric = Literal["revenue", "operating_cash_flow_net", "accounts_receivable"]
Formula = Literal["period_growth_v1", "period_difference_v1", "flow_to_flow_ratio_v1", "stock_to_flow_ratio_v1", "growth_gap_pp_v1"]
CalculationSlot = Literal["revenue_growth", "revenue_difference", "operating_cash_flow_net_growth", "accounts_receivable_growth",
    "ocf_revenue_ratio_2023", "ocf_revenue_ratio_2024", "ar_revenue_ratio_2023", "ar_revenue_ratio_2024", "revenue_ocf_growth_gap_pp"]
SLOT_FORMULAS = {
    "revenue_difference": "period_difference_v1",
    "revenue_growth": "period_growth_v1", "operating_cash_flow_net_growth": "period_growth_v1",
    "accounts_receivable_growth": "period_growth_v1", "ocf_revenue_ratio_2023": "flow_to_flow_ratio_v1",
    "ocf_revenue_ratio_2024": "flow_to_flow_ratio_v1", "ar_revenue_ratio_2023": "stock_to_flow_ratio_v1",
    "ar_revenue_ratio_2024": "stock_to_flow_ratio_v1", "revenue_ocf_growth_gap_pp": "growth_gap_pp_v1",
}
FORMULA_UNITS = {formula: "RATIO" for formula in SLOT_FORMULAS.values()}
FORMULA_UNITS.update(period_difference_v1="CNY_YUAN", growth_gap_pp_v1="PERCENTAGE_POINT")
RecordKind = Literal["EVIDENCE", "OBSERVATION", "CALCULATION", "PHENOMENON", "JUDGMENT", "GAP", "COMPARISON"]
StopReason = Literal["ANSWER_REQUIREMENTS_MET", "NO_ACTIONABLE_GAP", "NO_PROGRESS", "ROUND_LIMIT",
    "ACTION_LIMIT", "ANALYSIS_LIMIT", "COST_LIMIT", "TIME_LIMIT", "CONTEXT_INSUFFICIENT",
    "NEEDS_INPUT", "REQUIRES_NEW_SNAPSHOT", "MODEL_OUTPUT_INVALID", "EXTERNAL_RESULT_UNKNOWN", "CANCELLED"]


class V2Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, arbitrary_types_allowed=True,
                              allow_inf_nan=False, revalidate_instances="always")


class FinancialScope(V2Model):
    companies: tuple[Company, ...] = Field(min_length=1, max_length=3)
    fiscal_years: tuple[Literal[2023], Literal[2024]] = (2023, 2024)
    as_of: FinancialDate

    @model_validator(mode="after")
    def closed_scope(self):
        if len(set(self.companies)) != len(self.companies):
            raise ValueError("公司不得重复")
        if self.as_of != pd.Timestamp("2025-04-30"):
            raise ValueError("首版只开放已登记截止日2025-04-30")
        return self


class PlanningRequest(V2Model):
    request_id: Identifier
    question: str = Field(min_length=2, max_length=4000)
    explicit_scope: FinancialScope | None = None
    parent_task_id: Identifier | None = None


class VersionRef(V2Model):
    record_id: Identifier
    version: int = Field(gt=0)
    kind: RecordKind


class AnswerRequirement(V2Model):
    requirement_id: Identifier
    description: str = Field(min_length=2)
    kind: Literal["FULL_COMPARISON", "REVENUE_CHANGE", "CASH_MATCHING", "RECEIVABLE_RELATION", "DISCLOSURE_CONTEXT"]
    mandatory: bool = True


class MaterialNeed(V2Model):
    local_id: Identifier
    company_id: Company
    fiscal_year: Literal[2023, 2024] | None = None
    kind: Literal["BACKGROUND", "METRIC", "CALCULATION", "TEXT_EVIDENCE", "EXTEND_EXCERPT", "HUMAN_REVIEW", "CLARIFICATION"]
    metric_id: Metric | None = None
    formula_id: Formula | None = None
    calculation_slot: CalculationSlot | None = None
    query: str | None = Field(default=None, max_length=300)
    locator_ref: VersionRef | None = None
    purpose: str = Field(min_length=2)
    target_refs: tuple[VersionRef, ...] = ()
    answer_requirement_ids: tuple[Identifier, ...] = ()
    mandatory: bool = False
    completion_condition: str = Field(min_length=2)
    priority_reason: str = Field(min_length=2)

    @model_validator(mode="after")
    def capability_arguments(self):
        expected = {"METRIC": "metric_id", "CALCULATION": "formula_id", "BACKGROUND": "query",
                    "TEXT_EVIDENCE": "query", "EXTEND_EXCERPT": "locator_ref"}.get(self.kind)
        for field in ("metric_id", "formula_id", "query", "locator_ref"):
            if (getattr(self, field) is not None) != (field == expected):
                raise ValueError("资料类型与能力参数不一致")
        if self.kind == "METRIC" and self.fiscal_year is None:
            raise ValueError("指标必须指定财年")
        if self.kind == "CALCULATION":
            if self.calculation_slot is None or SLOT_FORMULAS[self.calculation_slot] != self.formula_id:
                raise ValueError("计算需求必须指定已有槽及其登记公式")
        elif self.calculation_slot is not None:
            raise ValueError("非计算需求不得指定计算槽")
        if self.query and any(s in self.query.lower() for s in ("http://", "https://", "file://", "<script")):
            raise ValueError("查询不能扩大外部权限")
        return self


class PlanProposal(V2Model):
    input_goal_version: int = Field(gt=0)
    protocol_id: Literal["revenue_quality_v2"] = "revenue_quality_v2"
    scope: FinancialScope | None
    goal: str | None = None
    answer_requirements: tuple[AnswerRequirement, ...] = ()
    clarification_questions: tuple[str, ...] = ()
    needs: tuple[MaterialNeed, ...] = ()


class TaskDraft(V2Model):
    request: PlanningRequest
    scope: FinancialScope | None = None
    goal_version: int = Field(default=1, gt=0)
    clarification_questions: tuple[str, ...] = ()


class TaskSpecV2(V2Model):
    schema_version: Literal[2] = 2
    workflow: Literal["UNIFIED_V2"] = "UNIFIED_V2"
    request: PlanningRequest
    scope: FinancialScope
    confirmed_goal: str = Field(min_length=2)
    answer_requirements: tuple[AnswerRequirement, ...] = Field(min_length=1)
    goal_version: int = Field(default=1, gt=0)
    protocol_id: Literal["revenue_quality_v2"] = "revenue_quality_v2"
    protocol_sha256: Digest
    source_snapshot_id: Identifier
    source_snapshot_sha256: Digest
    capabilities_sha256: Digest

    @model_validator(mode="after")
    def explicit_scope_unchanged(self):
        if self.request.explicit_scope is not None and self.request.explicit_scope != self.scope:
            raise ValueError("显式范围冲突，必须先澄清")
        ids = [r.requirement_id for r in self.answer_requirements]
        if len(ids) != len(set(ids)):
            raise ValueError("回答要求ID重复")
        return self

    @property
    def digest(self):
        return stable_sha256(self.model_dump(mode="json"))


class SourceLocator(V2Model):
    snapshot_id: Identifier
    document_id: Identifier
    document_sha256: Digest
    document_published_on: FinancialDate
    pdf_page: int = Field(gt=0)
    line_start: int = Field(gt=0)
    line_end: int = Field(gt=0)
    text: str = Field(min_length=1)

    @model_validator(mode="after")
    def ordered_lines(self):
        if self.line_end < self.line_start:
            raise ValueError("原文行范围逆序")
        return self


class StatementProof(V2Model):
    provider: Literal["EASTMONEY"]
    endpoint: Literal["https://emweb.securities.eastmoney.com/PC_HSF10/NewFinanceAnalysis/lrbAjaxNew"]
    parameters: dict[str, str]
    response_sha256: Digest
    json_pointer: Literal["/data/0/OPERATE_INCOME"]
    company_id: Company
    fiscal_year: int
    metric_id: Literal["revenue"]
    statement_scope: Literal["CONSOLIDATED"]
    period_start: FinancialDate
    period_end: FinancialDate
    notice_date: FinancialDate
    version_date: FinancialDate
    value: str
    unit: Literal["CNY_YUAN"]


class SourceExcerpt(V2Model):
    kind: Literal["EVIDENCE"] = "EVIDENCE"
    company_id: Company
    fiscal_year: Literal[2023, 2024]
    attribution: Literal["COMPANY_DISCLOSURE", "PROGRAM_EXTRACTED"]
    locators: tuple[SourceLocator, ...]
    statement: StatementProof | None = Field(default=None, exclude_if=lambda v: v is None)

    @model_validator(mode="after")
    def check_provenance(self):
        if bool(self.locators) == bool(self.statement):
            raise ValueError("Provide one kind of source evidence")
        if self.statement and (self.statement.company_id != self.company_id
                               or self.statement.fiscal_year != self.fiscal_year
                               or self.attribution != "PROGRAM_EXTRACTED"):
            raise ValueError("Structured proof disagrees with the evidence identity")
        return self


class ObservationV2(MetricObservation):
    """New boundary dates/finite values; existing S2 validators remain active."""
    model_config = V2Model.model_config
    company_id: Company
    metric_id: Metric
    fiscal_year: Literal[2023, 2024]
    period_start: FinancialDate | None
    period_end: FinancialDate | None
    observed_at: FinancialDate | None
    document_published_on: FinancialDate
    currency: Literal["CNY"]
    statement_scope: Literal["CONSOLIDATED"]

    @model_validator(mode="after")
    def finite_standard_value(self):
        if self.standard_value is not None and not self.standard_value.is_finite():
            raise ValueError("标准值必须有限")
        return self


class ObservationRecord(V2Model):
    kind: Literal["OBSERVATION"] = "OBSERVATION"
    observation: ObservationV2
    dependencies: tuple[VersionRef, ...] = Field(min_length=1)


class CalculationV2(CalculationResult):
    model_config = V2Model.model_config
    company_id: Company
    comparison_period: tuple[Literal[2023, 2024], Literal[2023, 2024]]
    currency: Literal["CNY"]
    statement_scope: Literal["CONSOLIDATED"]

    @model_validator(mode="after")
    def finite_value(self):
        if self.value is not None and not self.value.is_finite():
            raise ValueError("计算值必须有限")
        return self


class CalculationRecord(V2Model):
    kind: Literal["CALCULATION"] = "CALCULATION"
    calculation: CalculationV2
    dependencies: tuple[VersionRef, ...] = Field(min_length=1)
    slot: CalculationSlot

    @model_validator(mode="after")
    def registered_formula(self):
        if (SLOT_FORMULAS[self.slot] != self.calculation.formula_id
                or FORMULA_UNITS[self.calculation.formula_id] != self.calculation.output_unit):
            raise ValueError("计算槽与登记公式或单位不一致")
        period = (int(self.slot[-4:]),) * 2 if self.slot.endswith(("2023", "2024")) else (2023, 2024)
        if self.calculation.comparison_period != period:
            raise ValueError("计算槽与真实比较期间不一致")
        return self


class PhenomenonRecord(V2Model):
    kind: Literal["PHENOMENON"] = "PHENOMENON"
    company_id: Company
    fiscal_year: Literal[2023, 2024]
    phenomenon_type: Literal["NUMERIC", "DISCLOSURE", "COMPOSITE"]
    statement: str = Field(min_length=2)
    relevance: str = Field(min_length=2)
    limitations: tuple[str, ...] = ()
    dependencies: tuple[VersionRef, ...] = Field(min_length=1)


class JudgmentRecord(V2Model):
    kind: Literal["JUDGMENT"] = "JUDGMENT"
    company_id: Company
    fiscal_year: Literal[2023, 2024]
    statement: str = Field(min_length=2)
    basis_summary: str = Field(min_length=2)
    status: Literal["QUALIFIED_SUPPORTED", "WEAKENED", "INSUFFICIENT", "CONFLICT", "UNVERIFIABLE"]
    assertion_ceiling: str = Field(min_length=2)
    limitations: tuple[str, ...] = Field(min_length=1)
    phenomenon_refs: tuple[VersionRef, ...] = Field(min_length=1)
    gap_refs: tuple[VersionRef, ...] = ()
    dependencies: tuple[VersionRef, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def reference_types(self):
        if any(r.kind != "PHENOMENON" for r in self.phenomenon_refs) or any(r.kind != "GAP" for r in self.gap_refs):
            raise ValueError("现象/缺口引用类型错误")
        return self


class GapRecord(V2Model):
    kind: Literal["GAP"] = "GAP"
    company_id: Company
    fiscal_year: Literal[2023, 2024]
    question: str = Field(min_length=2)
    importance_reason: str = Field(min_length=2)
    completion_condition: str = Field(min_length=2)
    status: Literal["OPEN", "RESOLVED", "LIMITED", "WAITING"]
    attempted_action_ids: tuple[Identifier, ...] = ()
    resolution_refs: tuple[VersionRef, ...] = ()
    resolution_evaluation: str | None = None
    dependencies: tuple[VersionRef, ...] = ()
    affected_record_ids: tuple[Identifier, ...] = ()
    answer_requirement_ids: tuple[Identifier, ...] = ()

    @model_validator(mode="after")
    def explicit_resolution(self):
        if not self.affected_record_ids and not self.answer_requirement_ids:
            raise ValueError("缺口必须关联受影响对象或回答要求")
        if self.status == "RESOLVED" and (not self.resolution_refs or not self.resolution_evaluation):
            raise ValueError("缺口关闭需要资料及满足条件评价")
        return self


class ComparisonRecord(V2Model):
    kind: Literal["COMPARISON"] = "COMPARISON"
    companies: tuple[Company, ...] = Field(min_length=2)
    comparison_period: tuple[Literal[2023], Literal[2024]]
    statement: str = Field(min_length=2)
    limitations: tuple[str, ...] = Field(min_length=1)
    dependencies: tuple[VersionRef, ...] = Field(min_length=2)


RecordPayload = Annotated[SourceExcerpt | ObservationRecord | CalculationRecord | PhenomenonRecord |
    JudgmentRecord | GapRecord | ComparisonRecord, Field(discriminator="kind")]
ModelRecordPayload = Annotated[PhenomenonRecord | JudgmentRecord | GapRecord, Field(discriminator="kind")]


class RecordVersion(V2Model):
    ref: VersionRef
    payload: RecordPayload
    lifecycle: Literal["CURRENT", "WITHDRAWN", "STALE"] = "CURRENT"
    validation: Literal["MECHANICALLY_VALIDATED", "REVIEW_REQUIRED", "REJECTED"]
    semantic_evaluation_source: Literal["MODEL_SELF", "PROGRAM", "HUMAN", "NONE"]
    revision: int = Field(gt=0)
    reason: str

    @model_validator(mode="after")
    def record_type(self):
        if self.ref.kind != self.payload.kind:
            raise ValueError("记录身份与内容类型不一致")
        return self


class RecordMutation(V2Model):
    operation: Literal["CREATE", "KEEP", "REVISE", "WITHDRAW"]
    local_id: Identifier | None = None
    target: VersionRef | None = None
    payload: ModelRecordPayload | None = None
    reason: str = Field(min_length=2)

    @model_validator(mode="after")
    def operation_shape(self):
        if self.operation == "CREATE":
            if self.local_id is None or self.target is not None or self.payload is None:
                raise ValueError("CREATE仅使用局部ID和新内容")
        elif self.target is None or self.local_id is not None:
            raise ValueError("既有项更新必须提供预期版本，不得分配ID")
        if self.operation == "REVISE" and (self.payload is None or self.payload.kind != self.target.kind):
            raise ValueError("REVISE不能改变记录类型")
        if self.operation in {"KEEP", "WITHDRAW"} and self.payload is not None:
            raise ValueError("保持/撤回不得带替换内容")
        return self


class EvidenceRelation(V2Model):
    judgment_ref: VersionRef
    source_ref: VersionRef
    source_fact_ref: VersionRef | None = Field(default=None, exclude_if=lambda v: v is None)
    locator_indexes: tuple[int, ...] = ()
    relation: Literal["SUPPORT", "WEAKEN", "CONTRADICT", "CONTEXT", "IRRELEVANT"]
    explanation: str = Field(min_length=2)
    assertion_ceiling: str = Field(min_length=2)
    evaluation_source: Literal["MODEL_SELF", "HUMAN", "PROGRAM"]

    @model_validator(mode="after")
    def reference_types(self):
        if self.judgment_ref.kind != "JUDGMENT" or self.source_ref.kind not in {"EVIDENCE", "OBSERVATION", "CALCULATION"}:
            raise ValueError("证据关系对象类型错误")
        if self.source_fact_ref is not None and self.source_fact_ref.kind != 'PHENOMENON':
            raise ValueError('来源事实关系只能限定到PHENOMENON')
        if any(i < 0 for i in self.locator_indexes):
            raise ValueError("定位索引不得为负")
        return self


class MaterialAction(V2Model):
    """Program compiled action; never execute directly from a model proposal."""
    action_id: Identifier
    need_ids: tuple[Identifier, ...] = Field(min_length=1)
    need: MaterialNeed
    scope: FinancialScope
    snapshot_id: Identifier
    tool: Literal["REGISTERED_METRIC", "REGISTERED_CALCULATION", "CORPUS_SEARCH", "REGISTERED_EXCERPT", "REQUEST_INPUT"]
    tool_version: str = Field(min_length=1)
    signature: Digest
    batch: int = Field(ge=0)
    round: int = Field(ge=0)
    work_item_id: Identifier
    read_windows: tuple["ReadWindow", ...] = ()

    @model_validator(mode="after")
    def tool_scope(self):
        expected = {"METRIC": "REGISTERED_METRIC", "CALCULATION": "REGISTERED_CALCULATION",
                    "BACKGROUND": "CORPUS_SEARCH", "TEXT_EVIDENCE": "CORPUS_SEARCH",
                    "EXTEND_EXCERPT": "REGISTERED_EXCERPT", "HUMAN_REVIEW": "REQUEST_INPUT",
                    "CLARIFICATION": "REQUEST_INPUT"}[self.need.kind]
        if self.tool != expected or self.need.company_id not in self.scope.companies:
            raise ValueError("程序动作与需求/范围不符")
        if bool(self.read_windows) != (self.tool == "REGISTERED_EXCERPT"):
            raise ValueError("原文扩展必须携登记读取范围")
        return self


class ReadWindow(V2Model):
    source_ref: VersionRef
    pdf_page: int = Field(gt=0)
    line_start: int = Field(gt=0)
    line_end: int = Field(gt=0)

    @model_validator(mode="after")
    def source_range(self):
        if self.source_ref.kind != "EVIDENCE" or self.line_end < self.line_start:
            raise ValueError("读取范围仅登记原文，行范围不能逆序")
        return self


class MaterialResult(V2Model):
    action_id: Identifier
    status: Literal["FOUND", "NO_HIT", "UNAVAILABLE", "AMBIGUOUS", "TRANSIENT_FAILURE", "NEEDS_INPUT", "REQUIRES_NEW_SNAPSHOT"]
    refs: tuple[VersionRef, ...] = ()
    content_sha256: Digest
    actual_need: MaterialNeed
    coverage: tuple[str, ...]
    failure_type: str | None = None
    actual_read_windows: tuple[ReadWindow, ...] = ()

    @model_validator(mode="after")
    def found_refs(self):
        if self.status == "FOUND" and not self.refs:
            raise ValueError("FOUND必须具有已核验资料引用")
        if self.status != "FOUND" and self.refs:
            raise ValueError("失败/未命中不得冒充已取得资料")
        return self


class MaterialDelta(V2Model):
    new_refs: tuple[VersionRef, ...] = ()
    expanded_refs: tuple[VersionRef, ...] = ()
    coverage_changes: tuple[str, ...] = ()
    affected_companies: tuple[Company, ...] = ()
    affected_need_ids: tuple[Identifier, ...] = ()
    effective_content_sha256: Digest


class CoverageItem(V2Model):
    requirement_id: Identifier
    company_id: Company | None = None
    blocking_need_ids: tuple[Identifier, ...] = ()
    blocking_prerequisite_keys: tuple[Digest, ...] = ()
    state: Literal["DELIVERED", "ACQUIRED_NOT_DELIVERED", "NO_HIT", "TOOL_FAILURE", "MISSING"]
    refs: tuple[VersionRef, ...] = ()
    reason: str = Field(min_length=2)

    @model_validator(mode="after")
    def prerequisite_state(self):
        if self.blocking_need_ids and self.state in {"DELIVERED", "ACQUIRED_NOT_DELIVERED"}:
            raise ValueError("未满足必需资料前提不得标记获得或交付")
        return self

    @property
    def key(self):
        return stable_sha256([self.company_id, self.requirement_id])

    @property
    def content_digest(self):
        """Material readiness identity, excluding diagnostic prose/history."""
        return stable_sha256({"company": self.company_id, "requirement": self.requirement_id,
            "state": self.state, "refs": sorted({r.model_dump_json() for r in self.refs}),
            "blocking": sorted(set(self.blocking_prerequisite_keys))})


class PlanningPacket(V2Model):
    draft: TaskDraft
    work_item_id: Identifier
    input_revision: Literal[0] = 0
    registered_companies: tuple[Company, ...]
    protocol_id: Literal["revenue_quality_v2"] = "revenue_quality_v2"
    protocol_sha256: Digest
    source_snapshot_id: Identifier
    source_snapshot_sha256: Digest
    capabilities_sha256: Digest
    capabilities: tuple[str, ...]
    source_coverage: tuple[CoverageItem, ...]
    limitations: tuple[str, ...]
    resolved_scope: FinancialScope | None = None
    clarification_answers: tuple[str, ...] = ()


class BaseChange(V2Model):
    company_id: Company
    comparison_period: tuple[Literal[2023], Literal[2024]]
    calculation_refs: tuple[VersionRef, ...] = Field(min_length=1)
    value: Decimal | None
    output_unit: CalculationUnit
    direction: Literal["INCREASE", "DECREASE", "UNCHANGED", "NOT_COMPARABLE"]
    status: Literal["VALID", "MISSING_INPUT", "ZERO_DENOMINATOR", "NEGATIVE_BASE", "INCOMPARABLE"]

    @model_validator(mode="after")
    def numeric_validity(self):
        if any(r.kind != "CALCULATION" for r in self.calculation_refs):
            raise ValueError("基础变化必须依赖登记计算")
        if self.status != "VALID" and (self.value is not None or self.direction != "NOT_COMPARABLE"):
            raise ValueError("无效计算不得伪造变化数值或方向")
        if self.status == "VALID" and (self.value is None or self.direction == "NOT_COMPARABLE"):
            raise ValueError("有效变化必须有数值和方向")
        return self


class ConfirmedPlanningContext(V2Model):
    """Frozen user instructions, never source evidence or scope authorization."""
    request_id: Identifier
    goal_version: int = Field(gt=0)
    spec_sha256: Digest
    planning_answers: tuple[str, ...] = ()
    origin: Literal["ACCEPTED_PLANNING", "DIRECT_SPEC_FIXTURE"]
    context_sha256: Digest

    @model_validator(mode="after")
    def identity(self):
        if self.context_sha256 != stable_sha256(self.model_dump(mode="json", exclude={"context_sha256"})):
            raise ValueError("确认规划上下文摘要不一致")
        if self.origin == "DIRECT_SPEC_FIXTURE" and self.planning_answers:
            raise ValueError("直接Spec夹具不能冒充用户规划答案")
        return self


class AnalysisPacket(V2Model):
    """Actual content envelope. U3a owns assembly/size/semantic coverage checks."""
    spec: TaskSpecV2
    company_id: Company
    work_item_id: Identifier
    input_revision: int = Field(ge=0)
    objective: str = Field(min_length=2)
    records: tuple[RecordVersion, ...]
    delta: MaterialDelta
    coverage: tuple[CoverageItem, ...]
    protocol_limits: tuple[str, ...]
    capabilities: tuple[str, ...]
    global_limits: tuple[str, ...]
    base_changes: tuple[BaseChange, ...] = ()
    relations: tuple[EvidenceRelation, ...] = ()
    history_records: tuple[RecordVersion, ...] = ()
    history_relations: tuple[EvidenceRelation, ...] = ()
    source_lock_sha256: Digest | None = None
    context_policy: dict[str, JsonValue] = Field(default_factory=dict)
    requirement_calculation_slots: dict[str, tuple[str, ...]] = Field(default_factory=dict)
    research_answers: tuple[str, ...] = ()  # U4 review context; never a verified source/ref.
    planning_context: ConfirmedPlanningContext | None = None
    material_needs: tuple[MaterialNeed, ...] = ()
    material_results: tuple[MaterialResult, ...] = ()
    research_needs: tuple[MaterialNeed, ...] = ()  # Original semantic needs, before read merging.

    @model_validator(mode="after")
    def company_coverage(self):
        ids = {r.requirement_id for r in self.spec.answer_requirements}
        if any(c.company_id != self.company_id or c.requirement_id not in ids for c in self.coverage):
            raise ValueError("分析资料覆盖串公司或越界")
        return self


class AnalysisProposal(V2Model):
    operation_id: Identifier
    packet_sha256: Digest
    input_revision: int = Field(ge=0)
    reviewed_refs: tuple[VersionRef, ...]
    mutations: tuple[RecordMutation, ...]
    relations: tuple[EvidenceRelation, ...]
    needs: tuple[MaterialNeed, ...]
    stop_reason: StopReason | None = None


class PacketIdentity(V2Model):
    work_item_id: Identifier
    role: Literal["PLANNER", "ANALYSIS", "WRITER"]
    company_id: Company | None = None
    input_revision: int = Field(ge=0)
    spec_sha256: Digest | None
    draft_sha256: Digest | None = None
    goal_version: int = Field(default=1, gt=0)
    packet_sha256: Digest
    prompt_sha256: Digest
    schema_sha256: Digest
    model_config_sha256: Digest
    interpretation_sha256: Digest

    @model_validator(mode="after")
    def task_identity(self):
        if self.role == "PLANNER":
            if self.draft_sha256 is None or self.spec_sha256 is not None:
                raise ValueError("规划绑定草稿，不伪造正式TaskSpec")
        elif self.spec_sha256 is None or self.draft_sha256 is not None:
            raise ValueError("分析/作者必须绑定已冻结TaskSpec")
        return self


class BudgetReservation(V2Model):
    probe_id: Identifier
    total_calls: int = Field(gt=0)
    probe_attempt: int = Field(gt=0)
    reserved_cost: Decimal = Field(ge=0)
    currency: str | None


class CallReceiptV2(V2Model):
    """Program receipt, never a parsed/accepted AnalysisProposal."""
    identity: PacketIdentity
    response: JsonValue
    reservation: BudgetReservation | None
    actual_cost: Decimal = Field(ge=0)
    mode: Literal["OFFLINE_FIXTURE"]


class RuntimePolicy(V2Model):
    schema_version: Literal[2] = 2
    live_enabled: Literal[False] = False
    execution_mode: Literal["OFFLINE_FIXTURE"] = "OFFLINE_FIXTURE"
    currency_limit: Decimal | None = Field(default=None, gt=0)
    writer_reserved_cost: Decimal | None = Field(default=None, gt=0)
    maximum_message_utf8_bytes: int | None = Field(default=None, gt=0)
    maximum_context_utf8_bytes: int | None = Field(default=None, gt=0)
    read_only_maximum_attempts: Literal[2] = 2
    model_maximum_attempts: Literal[1] = 1
    maximum_rounds: Literal[3] = 3
    maximum_actions_per_batch: Literal[2] = 2
    maximum_actions: Literal[6] = 6
    maximum_no_progress_batches: Literal[2] = 2


class ClarificationReply(V2Model):
    request_id: Identifier
    expected_goal_version: int = Field(gt=0)
    answers: tuple[str, ...] = Field(min_length=1)


class V2Event(V2Model):
    event: Identifier
    revision: int = Field(ge=0)
    work_item_id: Identifier | None = None
    operation_id: Identifier | None = None
    reason: str | None = None
    status: Literal["CREATED", "RUNNING", "WAITING_INPUT", "BLOCKED", "CANCELLED", "FAILED", "PARTIAL", "COMPLETED"] | None = None
    record_ref: VersionRef | None = None
    stale: tuple[Identifier, ...] = ()
    action: Identifier | None = None
    key: Digest | None = None
    exception_type: Identifier | None = None
    retryable: bool | None = None
    round: int | None = Field(default=None, ge=0)
    batch: int | None = Field(default=None, ge=0)
    delivery_id: Identifier | None = None
