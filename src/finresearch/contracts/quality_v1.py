"""Opt-in Q1 contracts. Old u5_1 artifacts retain their original schemas.

Parent requirements close registered calculation dependencies; answer items
measure individual questions. Model evaluations are never semantic certificates.
"""
from typing import Annotated, Literal
from pydantic import Field, model_validator
from . import research_v2 as r
from . import materials_v2 as m
from . import analysis_v2 as a

REVISION = 'unified_quality_1'

# Native acceptance and opt-in generation schemas use the same finite rules.
# ATTRIBUTED_EXPLANATION is the company-explanation class, not a generic
# synonym for every external speaker. Auditor descriptions use the separate
# finding attribution under DESCRIPTIVE_RELATION.
JUDGMENT_QUALIFIER_RULES = (
    ('claim_class', 'ATTRIBUTED_EXPLANATION', 'COMPANY_ATTRIBUTION'),
    ('claim_class', 'MECHANISM_HYPOTHESIS', 'UNVERIFIED_MECHANISM'),
    ('status', 'INSUFFICIENT', 'MISSING_EVIDENCE'),
    ('status', 'UNVERIFIABLE', 'MISSING_EVIDENCE'),
    ('status', 'CONFLICT', 'CONFLICT'))


class QuestionSpan(r.V2Model):
    start: int = Field(ge=0)
    end: int = Field(gt=0)
    text: str = Field(min_length=1)

    @model_validator(mode='after')
    def ordered(self):
        if self.end <= self.start or self.end - self.start != len(self.text):
            raise ValueError('问题跨度必须使用Unicode码点、左闭右开')
        return self


class AnswerItem(r.V2Model):
    item_id: r.Identifier
    parent_requirement_id: r.Identifier
    company_ids: tuple[r.Company, ...] = Field(min_length=1)
    question: str = Field(min_length=2)
    origin: Literal['EXPLICIT_USER_REQUEST', 'NECESSARY_DEPENDENCY']
    question_spans: tuple[QuestionSpan, ...] = ()
    mandatory: bool = True
    answer_expectations: tuple[str, ...] = Field(min_length=1)
    answer_mode: Literal['ANALYSIS', 'BACKGROUND'] = 'ANALYSIS'

    @model_validator(mode='after')
    def identity(self):
        if len(set(self.company_ids)) != len(self.company_ids):
            raise ValueError('问项公司重复')
        if self.origin == 'EXPLICIT_USER_REQUEST' and not self.question_spans:
            raise ValueError('显式问项必须绑定原问题跨度')
        return self


class TaskSpecQuality(r.TaskSpecV2):
    schema_version: Literal[3] = 3
    contract_revision: Literal['unified_quality_1'] = REVISION
    answer_items: tuple[AnswerItem, ...] = Field(min_length=1)

    @model_validator(mode='after')
    def items(self):
        validate_items(self.answer_items, self.answer_requirements, self.scope, self.request.question)
        if {item.parent_requirement_id for item in self.answer_items} != {r.requirement_id for r in self.answer_requirements}:
            raise ValueError('每个父要求必须有适用的问项，不生成无问项的协议要求')
        return self


def validate_items(items, requirements, scope, question):
    ids = [item.item_id for item in items]
    parents = {p.requirement_id for p in requirements}
    if len(set(ids)) != len(ids):
        raise ValueError('问项ID重复')
    for item in items:
        if item.parent_requirement_id not in parents or not set(item.company_ids) <= set(scope.companies):
            raise ValueError('问项超出父要求或公司范围')
        if item.answer_mode == 'BACKGROUND' and next(p.kind for p in requirements if p.requirement_id == item.parent_requirement_id) != 'DISCLOSURE_CONTEXT':
            raise ValueError('纯背景回答只适用于披露背景要求')
        for span in item.question_spans:
            if question[span.start:span.end] != span.text:
                raise ValueError('问项跨度与原问题不一致')


class MaterialNeedQuality(r.MaterialNeed):
    answer_item_ids: tuple[r.Identifier, ...] = ()
    origin: Literal['BASE_PREPARATION', 'PLANNED_PREPARATION', 'ANALYSIS_GAP']


class QualifierRequirement(r.V2Model):
    reason_code: Literal['COMPANY_ATTRIBUTION', 'AUDITOR_SCOPE', 'UNVERIFIED_MECHANISM',
                         'MISSING_EVIDENCE', 'CONFLICT', 'PARTIAL_QUOTE', 'SOURCE_BOUNDARY', 'COUNTEREVIDENCE']
    detail: str = Field(min_length=2)
    refs: tuple[r.VersionRef, ...] = ()


class JudgmentQuality(r.JudgmentRecord):
    answer_item_ids: tuple[r.Identifier, ...] = Field(min_length=1)
    claim_class: Literal['DESCRIPTIVE_RELATION', 'ATTRIBUTED_EXPLANATION', 'MECHANISM_HYPOTHESIS']
    qualifier_requirements: tuple[QualifierRequirement, ...] = ()
    limitations: tuple[str, ...] = ()

    @model_validator(mode='after')
    def qualifiers(self):
        codes = {q.reason_code for q in self.qualifier_requirements}
        for field, value, code in JUDGMENT_QUALIFIER_RULES:
            if getattr(self, field) != value or code in codes:
                continue
            if field == 'claim_class':
                raise ValueError('解释/假设缺少对应限定要求')
            if value == 'CONFLICT':
                raise ValueError('冲突判断缺少冲突限定')
            raise ValueError('不足判断缺少证据限定')
        return self


RecordPayloadQuality = Annotated[r.SourceExcerpt | r.ObservationRecord | r.CalculationRecord |
    r.PhenomenonRecord | JudgmentQuality | r.GapRecord | r.ComparisonRecord, Field(discriminator='kind')]
ModelPayloadQuality = Annotated[r.PhenomenonRecord | JudgmentQuality | r.GapRecord, Field(discriminator='kind')]


class RecordVersionQuality(r.RecordVersion):
    payload: RecordPayloadQuality


class RecordMutationQuality(r.RecordMutation):
    payload: ModelPayloadQuality | None = None


class AnalysisProposalQuality(r.AnalysisProposal):
    mutations: tuple[RecordMutationQuality, ...] = ()
    needs: tuple[MaterialNeedQuality, ...] = ()


class FindingReview(r.V2Model):
    finding_ref: r.VersionRef
    basis_refs: tuple[r.VersionRef, ...] = Field(min_length=1)
    observation: str = Field(min_length=2)
    contribution: Literal['DESCRIBE', 'SUPPORT', 'WEAKEN', 'CONTRADICT', 'CONTEXT']
    effect: str = Field(min_length=2)
    boundary: str = Field(min_length=2)


class AnswerItemEvaluation(r.V2Model):
    company_id: r.Company
    item_id: r.Identifier
    status: Literal['ANSWERED', 'LIMITED', 'OPEN']
    finding_refs: tuple[r.VersionRef, ...] = ()
    basis_refs: tuple[r.VersionRef, ...] = ()
    explanation: str = Field(min_length=2)
    limitation_requirements: tuple[QualifierRequirement, ...] = ()
    gap_refs: tuple[r.VersionRef, ...] = ()
    evaluation_source: Literal['MODEL_SELF'] = 'MODEL_SELF'
    finding_reviews: tuple[FindingReview, ...] = ()
    quote_ids: tuple[r.Identifier, ...] = ()

    @model_validator(mode='after')
    def meaning(self):
        if any(ref.kind not in {'PHENOMENON', 'JUDGMENT'} for ref in self.finding_refs):
            raise ValueError('回答发现只能引用现象或判断')
        if any(ref.kind != 'GAP' for ref in self.gap_refs):
            raise ValueError('回答缺口类型不符')
        if self.status == 'ANSWERED' and (not (self.finding_refs or self.quote_ids) or not self.basis_refs or self.gap_refs):
            raise ValueError('完整回答必须有发现及证据，不能携未决缺口')
        if self.status == 'LIMITED' and not self.limitation_requirements:
            raise ValueError('有限回答必须明确限定')
        return self


class NeedEvaluationQuality(a.NeedEvaluation):
    finding_refs: tuple[r.VersionRef, ...] = ()
    effect_summary: str = Field(min_length=2)
    not_used_reason: str | None = None

    @model_validator(mode='after')
    def used(self):
        if any(ref.kind not in {'PHENOMENON', 'JUDGMENT'} for ref in self.finding_refs):
            raise ValueError('需求发现只能引用现象或判断')
        if not self.finding_refs and not self.not_used_reason:
            raise ValueError('需求评价须说明发现或未使用原因')
        return self


class QuoteRange(r.V2Model):
    source_ref: r.VersionRef
    locator_index: int = Field(ge=0)
    start: int = Field(ge=0)
    end: int = Field(gt=0)


class QuoteUnit(r.V2Model):
    quote_id: r.Identifier
    source_refs: tuple[r.VersionRef, ...] = Field(min_length=1)
    ordered_ranges: tuple[QuoteRange, ...] = Field(min_length=1, max_length=2)
    raw_quote: str = Field(min_length=1)
    raw_quote_sha256: r.Digest
    issuer: Literal['COMPANY', 'AUDITOR', 'UNKNOWN']
    unit_type: Literal['SENTENCE', 'PARAGRAPH', 'TABLE_REGION']
    completeness: Literal['COMPLETE', 'PARTIAL', 'AMBIGUOUS']
    display_transform: Literal['IDENTITY', 'FOLD_WHITESPACE'] = 'IDENTITY'


class SourceSection(r.V2Model):
    """Program-derived registration from a locked report, never model supplied."""
    document_id: r.Identifier
    document_sha256: r.Digest
    page_start: int = Field(gt=0)
    page_end: int = Field(gt=0)
    issuer: Literal['COMPANY', 'AUDITOR']
    chapter: str = Field(min_length=2)
    registration_basis: str = Field(min_length=2)

    @model_validator(mode='after')
    def ordered(self):
        if self.page_end < self.page_start:
            raise ValueError('章节页范围逆序')
        return self


class DisclosureClaimQuality(r.V2Model):
    phenomenon_ref: r.VersionRef
    quote_id: r.Identifier
    quote: str = Field(min_length=2)
    issuer: Literal['COMPANY', 'AUDITOR', 'UNKNOWN']


class AnalysisResponseQuality(r.V2Model):
    contract_revision: Literal['unified_quality_1'] = REVISION
    proposal: AnalysisProposalQuality
    numeric_claims: tuple[a.NumericClaim, ...] = ()
    disclosure_claims: tuple[DisclosureClaimQuality, ...] = ()
    requirement_evaluations: tuple[a.RequirementEvaluation, ...]
    answer_item_evaluations: tuple[AnswerItemEvaluation, ...]
    need_evaluations: tuple[NeedEvaluationQuality, ...] = ()


class AcceptedAnalysisEnvelope(r.V2Model):
    contract_revision: Literal['unified_quality_1'] = REVISION
    identity: r.PacketIdentity
    raw_response_sha256: r.Digest
    canonical_response_sha256: r.Digest
    response: AnalysisResponseQuality
    normalization_map: tuple[dict, ...] = ()

    @model_validator(mode='after')
    def hashes(self):
        from .metrics import stable_sha256
        p = self.response.proposal
        if self.identity.role != 'ANALYSIS' or (p.packet_sha256, p.input_revision) != (self.identity.packet_sha256, self.identity.input_revision):
            raise ValueError('接受包身份不一致')
        if self.canonical_response_sha256 != stable_sha256(self.response.model_dump(mode='json')):
            raise ValueError('接受包规范响应摘要不符')
        return self


class PlanProposalQuality(r.PlanProposal):
    contract_revision: Literal['unified_quality_1'] = REVISION
    answer_items: tuple[AnswerItem, ...]
    needs: tuple[MaterialNeedQuality, ...] = ()


class AcceptedPlanQuality(m.AcceptedPlan):
    spec: TaskSpecQuality
    # Independent bindings can share one actual read. The compiler limits
    # executable actions; a raw binding count must not consume that budget.
    needs: tuple[MaterialNeedQuality, ...] = Field(min_length=1)
    planned_needs: tuple[MaterialNeedQuality, ...] = ()

    @model_validator(mode='after')
    def quality_needs(self):
        all_needs = (*self.needs, *self.planned_needs)
        ids = [n.local_id for n in all_needs]
        if len(ids) != len(set(ids)):
            raise ValueError('准备队列需求ID重复')
        items = {i.item_id: i for i in self.spec.answer_items}
        for n in all_needs:
            if n.origin != ('BASE_PREPARATION' if n in self.needs else 'PLANNED_PREPARATION'):
                raise ValueError('准备需求预算池不符')
            if n.target_refs or n.locator_ref or n.kind not in {'METRIC', 'CALCULATION', 'BACKGROUND', 'TEXT_EVIDENCE'}:
                raise ValueError('准备阶段不得引用未来分析对象')
            if n.company_id not in self.spec.scope.companies or not set(n.answer_requirement_ids) <= {r.requirement_id for r in self.spec.answer_requirements}:
                raise ValueError('准备需求范围不符')
            if not n.answer_item_ids or any(i not in items or n.company_id not in items[i].company_ids or items[i].parent_requirement_id not in n.answer_requirement_ids for i in n.answer_item_ids):
                raise ValueError('准备需求缺少合法问项绑定')
        return self


class PlanningStateQuality(m.PlanningState):
    proposal: PlanProposalQuality | None = None
    accepted: AcceptedPlanQuality | None = None


class MaterialResultQuality(r.MaterialResult):
    actual_need: MaterialNeedQuality
    source_verification: dict | None = Field(default=None, exclude_if=lambda v: v is None)


class MaterialActionQuality(r.MaterialAction):
    need: MaterialNeedQuality
    exact_source_sha256: r.Digest | None = Field(default=None, exclude_if=lambda v: v is None)

    @model_validator(mode="after")
    def tool_scope(self):
        if self.exact_source_sha256 is not None and self.tool == "REGISTERED_EXCERPT":
            if (self.need.kind != "TEXT_EVIDENCE" or self.need.company_id not in self.scope.companies
                    or self.read_windows):
                raise ValueError("审阅范围首读必须绑定指定公司和原文需求")
            return self
        return super().tool_scope()


MaterialActionQuality.model_rebuild(_types_namespace={'ReadWindow': r.ReadWindow})


class MaterialBundleQuality(m.MaterialBundle):
    requested_needs: tuple[MaterialNeedQuality, ...]
    records: tuple[RecordVersionQuality, ...]
    results: tuple[MaterialResultQuality, ...]
    actions: tuple[MaterialActionQuality, ...]
    preparation_status: dict[str, str] = Field(default_factory=dict)


class AnalysisPacketQuality(r.AnalysisPacket):
    spec: TaskSpecQuality
    records: tuple[RecordVersionQuality, ...]
    history_records: tuple[RecordVersionQuality, ...] = ()
    material_needs: tuple[MaterialNeedQuality, ...] = ()
    research_needs: tuple[MaterialNeedQuality, ...] = ()
    material_results: tuple[MaterialResultQuality, ...] = ()
    quote_units: tuple[QuoteUnit, ...] = ()
    preparation_status: dict[str, str] = Field(default_factory=dict)
    source_sections: tuple[SourceSection, ...] = ()
    page_line_counts: dict[str, int] = Field(default_factory=dict)
    previous_answer_items: tuple[dict, ...] = ()
    planning_leaf_workset: dict | None = Field(default=None, exclude_if=lambda v: v is None)


class Qualifier(r.V2Model):
    qualifier_id: r.Identifier
    requirement: QualifierRequirement
    applies_to_refs: tuple[r.VersionRef, ...] = ()
    item_ids: tuple[r.Identifier, ...] = ()
    mandatory: Literal[True] = True
    company_ids: tuple[r.Company, ...] = ()


class AuthorInputQuality(r.V2Model):
    """Read-only handoff used by the Q6 final packet assembler."""
    contract_revision: Literal['unified_quality_1'] = REVISION
    spec: TaskSpecQuality
    accepted_commit_ids: tuple[r.Identifier, ...]
    quote_units: tuple[QuoteUnit, ...]
    qualifiers: tuple[Qualifier, ...]


class AnswerOutline(r.V2Model):
    company_id: r.Company
    item_id: r.Identifier
    status: Literal['ANSWERED', 'LIMITED', 'OPEN', 'PENDING_RECHECK', 'UNEVALUATED']
    finding_refs: tuple[r.VersionRef, ...] = ()
    quote_ids: tuple[r.Identifier, ...] = ()
    qualifier_ids: tuple[r.Identifier, ...] = ()
    number_refs: tuple[r.VersionRef, ...] = ()


class WriterPacketQuality(AuthorInputQuality):
    """Q6 frozen author input; every catalog is measured and identity-bound."""
    work_item_id: r.Identifier
    input_revision: int = Field(ge=0)
    stop_reason: r.StopReason
    effective_records: tuple[RecordVersionQuality, ...]
    relations: tuple[r.EvidenceRelation, ...]
    answer_outline: tuple[AnswerOutline, ...]
    source_sections: tuple[SourceSection, ...]
    page_line_counts: dict[str, int]
    final_revision: int = Field(ge=0)
    source_lock_sha256: r.Digest
    context_policy: dict
    planning_context: r.ConfirmedPlanningContext
    research_answers: tuple[str, ...] = ()
    stop_detail: dict
    number_slots: tuple['NumberSlotQuality', ...]


class NumberSlotQuality(r.V2Model):
    number_slot_id: r.Identifier
    record_ref: r.VersionRef
    company_id: r.Company
    fiscal_year: Literal[2023, 2024]
    metric_or_slot: str
    period: tuple[int, ...]
    output_unit: str
    allowed_format: Literal['AMOUNT_CNY', 'RATIO_PERCENT', 'PERCENTAGE_POINT']


class ProseClause(r.V2Model):
    start: int = Field(ge=0)
    end: int = Field(gt=0)
    claim_refs: tuple[r.VersionRef, ...] = Field(min_length=1)
    item_ids: tuple[r.Identifier, ...] = Field(min_length=1)
    basis_refs: tuple[r.VersionRef, ...] = ()
    qualifier_ids: tuple[r.Identifier, ...] = ()


class ProseSegment(r.V2Model):
    kind: Literal['PROSE'] = 'PROSE'
    text: str = Field(min_length=1)
    clauses: tuple[ProseClause, ...] = Field(min_length=1)

    @model_validator(mode='after')
    def spans(self):
        if any(not 0 <= c.start < c.end <= len(self.text) or any(r.kind not in {'PHENOMENON', 'JUDGMENT'} for r in c.claim_refs) for c in self.clauses):
            raise ValueError('转述子句范围或命题引用类型不符')
        return self


class NumberSegment(r.V2Model):
    kind: Literal['NUMBER'] = 'NUMBER'
    number_slot_id: r.Identifier
    company_id: r.Company
    fiscal_year: Literal[2023, 2024]
    claim_refs: tuple[r.VersionRef, ...] = Field(min_length=1)
    item_ids: tuple[r.Identifier, ...] = Field(min_length=1)
    format: Literal['AMOUNT_CNY', 'RATIO_PERCENT', 'PERCENTAGE_POINT']
    decimal_places: int = Field(ge=0, le=4)


class QuoteSegment(r.V2Model):
    kind: Literal['QUOTE'] = 'QUOTE'
    quote_id: r.Identifier
    item_ids: tuple[r.Identifier, ...] = Field(min_length=1)


class QualifierSegment(r.V2Model):
    kind: Literal['QUALIFIER'] = 'QUALIFIER'
    qualifier_id: r.Identifier


class AuthoredQualifierSegment(r.V2Model):
    """AI-written limitation; IDs declare coverage, not semantic equivalence."""
    kind: Literal['AUTHORED_QUALIFIER'] = 'AUTHORED_QUALIFIER'
    text: str = Field(min_length=2)
    qualifier_ids: tuple[r.Identifier, ...] = Field(min_length=1)
    scope: Literal['PARAGRAPH', 'DOCUMENT'] = 'PARAGRAPH'


class ConnectiveSegment(r.V2Model):
    kind: Literal['CONNECTIVE'] = 'CONNECTIVE'
    text: str = Field(min_length=1)


ArticleSegmentQuality = Annotated[ProseSegment | NumberSegment | QuoteSegment | QualifierSegment | AuthoredQualifierSegment | ConnectiveSegment, Field(discriminator='kind')]


class ArticleParagraphQuality(r.V2Model):
    paragraph_id: r.Identifier
    optional_heading: str | None = None
    segments: tuple[ArticleSegmentQuality, ...] = Field(min_length=1)


class ArticleCoverageQuality(r.V2Model):
    company_id: r.Company
    item_id: r.Identifier
    paragraph_ids: tuple[r.Identifier, ...] = Field(min_length=1)


class ArticleDraftQuality(r.V2Model):
    contract_revision: Literal['unified_quality_1'] = REVISION
    authoring_mode: Literal['SEGMENT_ASSEMBLY', 'AI_PARAGRAPHS'] = 'SEGMENT_ASSEMBLY'
    final_revision: int = Field(ge=0)
    final_packet_sha256: r.Digest
    paragraphs: tuple[ArticleParagraphQuality, ...] = Field(min_length=1)
    coverage: tuple[ArticleCoverageQuality, ...] = Field(min_length=1)

    @model_validator(mode='after')
    def unique(self):
        ids = {p.paragraph_id for p in self.paragraphs}
        bindings = {(c.company_id, c.item_id) for c in self.coverage}
        if (len(ids) != len(self.paragraphs) or len(bindings) != len(self.coverage)
                or any(len(set(c.paragraph_ids)) != len(c.paragraph_ids) or any(p not in ids for p in c.paragraph_ids) for c in self.coverage)):
            raise ValueError('文章段落重复或覆盖引用越界')
        return self


WriterPacketQuality.model_rebuild()


from .article_v2 import SealedPublicationV2


class SealedPublicationQuality(SealedPublicationV2):
    """Same six sealed outputs; explicitly dispatch without upgrading u5_1."""
    schema_version: Literal[3] = 3
    contract_revision: Literal['unified_quality_1'] = REVISION
