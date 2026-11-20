"""U0 structured article/citation boundary; writer/renderer arrive in U5."""
from typing import Literal

from pydantic import Field, model_validator

from .research_v2 import (Company, CoverageItem, Digest, EvidenceRelation, Formula, Identifier, RecordVersion,
                          SourceLocator, StopReason, TaskSpecV2, V2Model, VersionRef, ConfirmedPlanningContext)


class NumberRef(V2Model):
    record_ref: VersionRef
    company_id: Company
    fiscal_year: Literal[2023, 2024]
    format: Literal["AMOUNT_CNY", "RATIO_PERCENT", "PERCENTAGE_POINT"]
    decimal_places: int = Field(ge=0, le=4)

    @model_validator(mode="after")
    def numeric_source(self):
        if self.record_ref.kind not in {"OBSERVATION", "CALCULATION"}:
            raise ValueError("数字只能来自登记观察/计算")
        return self


class ArticleSpan(V2Model):
    text: str | None = Field(default=None, min_length=1)
    number_ref: NumberRef | None = None
    judgment_refs: tuple[VersionRef, ...] = ()
    citation_refs: tuple[VersionRef, ...] = ()
    assertion_kind: Literal["FACT", "DISCLOSURE", "INFERENCE", "LIMITATION", "TRANSITION"]
    notice_id: Identifier | None = None  # U5 exact compulsory qualifier, never a financial source.

    @model_validator(mode="after")
    def controlled_text(self):
        if (self.text is None) == (self.number_ref is None):
            raise ValueError("片段必须且只能选择文字或数字槽")
        if self.text and any(s in self.text.lower() for s in ("<", ">", "http://", "https://", "file://", "](")):
            raise ValueError("正文不接受HTML或自定链接")
        if any(r.kind != "JUDGMENT" for r in self.judgment_refs):
            raise ValueError("判断引用类型错误")
        if any(r.kind not in {"EVIDENCE", "OBSERVATION", "CALCULATION", "COMPARISON"} for r in self.citation_refs):
            raise ValueError("引用依据类型错误")
        return self


class ArticleParagraph(V2Model):
    paragraph_id: Identifier
    optional_heading: str | None = None
    spans: tuple[ArticleSpan, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def safe_heading(self):
        if self.optional_heading is not None:
            ArticleSpan(text=self.optional_heading, assertion_kind="TRANSITION")
        return self


class ArticleCoverage(V2Model):
    requirement_id: Identifier
    company_id: Company | None = None  # Historical U0 drafts readable; U5 requires explicit company.
    paragraph_ids: tuple[Identifier, ...] = Field(min_length=1)


class ArticleDraft(V2Model):
    final_revision: int = Field(ge=0)
    final_packet_sha256: Digest
    paragraphs: tuple[ArticleParagraph, ...] = Field(min_length=1)
    coverage: tuple[ArticleCoverage, ...]

    @model_validator(mode="after")
    def unique_paragraphs(self):
        ids = [p.paragraph_id for p in self.paragraphs]
        if len(ids) != len(set(ids)) or any(p not in ids for c in self.coverage for p in c.paragraph_ids):
            raise ValueError("段落重复或覆盖引用未知段落")
        return self


class FinalPacket(V2Model):
    spec: TaskSpecV2
    final_revision: int = Field(ge=0)
    effective_records: tuple[RecordVersion, ...]
    disputes: tuple[RecordVersion, ...]
    unresolved_gaps: tuple[VersionRef, ...]
    coverage: tuple[CoverageItem, ...]
    stop_reason: StopReason
    citation_whitelist: tuple[VersionRef, ...]
    limitations: tuple[str, ...]
    relations: tuple[EvidenceRelation, ...] = ()

    @model_validator(mode="after")
    def effective_whitelist(self):
        if any(r.lifecycle != "CURRENT" or r.validation == "REJECTED" for r in self.effective_records):
            raise ValueError("最终有效集不得包含撤回/失效/拒绝记录")
        refs = {r.ref.model_dump_json() for r in self.effective_records}
        if any(r.model_dump_json() not in refs or r.kind not in {"EVIDENCE", "OBSERVATION", "CALCULATION", "COMPARISON"} for r in self.citation_whitelist):
            raise ValueError("引用白名单不属于最终有效依据")
        return self


class CitationTarget(V2Model):
    ref: VersionRef
    locators: tuple[SourceLocator, ...] = ()
    calculation_input_refs: tuple[VersionRef, ...] = ()
    formula_id: Formula | None = None

    @model_validator(mode="after")
    def target_type(self):
        if self.ref.kind == "EVIDENCE":
            if not self.locators or self.calculation_input_refs or self.formula_id:
                raise ValueError("原文引用需物理页/行定位")
        elif self.ref.kind == "CALCULATION":
            if not self.calculation_input_refs or not self.formula_id or self.locators:
                raise ValueError("计算引用需公式及输入引用")
        else:
            raise ValueError("引用目标仅原文/计算，其他记录先展开依赖")
        return self


class PublicationManifestV2(V2Model):
    schema_version: Literal[2] = 2
    workflow: Literal["UNIFIED_V2"] = "UNIFIED_V2"
    task_id: Identifier
    spec_sha256: Digest
    final_revision: int = Field(ge=0)
    final_packet_sha256: Digest
    article_sha256: Digest
    citation_map_sha256: Digest
    report_sha256: Digest
    final_state_sha256: Digest
    semantic_review: Literal["NOT_INDEPENDENTLY_VERIFIED", "HUMAN_REVIEWED"]


class AuthorCoverage(V2Model):
    company_id: Company
    requirement_id: Identifier
    status: Literal["MET", "LIMITED", "OPEN", "PENDING_RECHECK", "UNEVALUATED"]
    basis_refs: tuple[VersionRef, ...]
    explanation: str
    limitations: tuple[str, ...]


class AuthorNotice(V2Model):
    notice_id: Identifier
    text: str
    citation_refs: tuple[VersionRef, ...] = ()


class AuthorComparison(V2Model):
    """Program-built comparable series of existing calculations, no new fact ID."""
    slot: str
    comparison_period: tuple[Literal[2023, 2024], Literal[2023, 2024]]
    output_unit: Literal["RATIO", "PERCENTAGE_POINT"]
    currency: Literal["CNY"] = "CNY"
    statement_scope: Literal["CONSOLIDATED"] = "CONSOLIDATED"
    value_refs: tuple[VersionRef, ...]
    unusable_refs: tuple[VersionRef, ...]
    missing_companies: tuple[Company, ...]
    status: Literal["COMPARABLE", "LIMITED"]
    limitation: str


class WriterPacket(FinalPacket):
    """U5 actual author view, distinct from historical U0 FinalPacket."""
    contract_revision: Literal["u5_1"] = "u5_1"
    work_item_id: Identifier
    input_revision: int = Field(ge=0)
    source_lock_sha256: Digest
    planning_context: ConfirmedPlanningContext
    answer_coverage: tuple[AuthorCoverage, ...]
    required_notices: tuple[AuthorNotice, ...]
    research_answers: tuple[str, ...]
    stop_detail: str
    context_policy: dict
    comparison_series: tuple[AuthorComparison, ...] = ()

    @model_validator(mode="after")
    def author_identity(self):
        if self.input_revision != self.final_revision or self.planning_context.spec_sha256 != self.spec.digest:
            raise ValueError("作者输入revision/目标身份不一致")
        expected = {(c, r.requirement_id) for c in self.spec.scope.companies for r in self.spec.answer_requirements}
        actual = [(c.company_id, c.requirement_id) for c in self.answer_coverage]
        if len(actual) != len(set(actual)) or set(actual) != expected:
            raise ValueError("作者全局回答覆盖不完整")
        records = {(r.ref.record_id,r.ref.version,r.ref.kind):r for r in self.effective_records}
        for series in self.comparison_series:
            companies=set()
            for ref in (*series.value_refs,*series.unusable_refs):
                r=records.get((ref.record_id,ref.version,ref.kind))
                if r is None or ref.kind!='CALCULATION':
                    raise ValueError('比较数列必须引用最终有效计算')
                c=r.payload.calculation
                if (r.payload.slot,c.comparison_period,c.output_unit,c.currency,c.statement_scope)!=(series.slot,series.comparison_period,series.output_unit,series.currency,series.statement_scope) or c.company_id in companies:
                    raise ValueError('比较数列口径不一致或串公司')
                if (ref in series.value_refs)!=(c.status=='VALID'):
                    raise ValueError('不可比结果不能当有效比较值')
                companies.add(c.company_id)
            if companies & set(series.missing_companies) or companies | set(series.missing_companies) != set(self.spec.scope.companies):
                raise ValueError('比较数列公司覆盖不完整')
            if (series.status=='COMPARABLE')!= (not series.unusable_refs and not series.missing_companies):
                raise ValueError('比较数列状态不实')
        return self


class SealedPublicationV2(PublicationManifestV2):
    """U5 manifest binds bytes of all reader/export artifacts and author work."""
    contract_revision: Literal["u5_1"] = "u5_1"
    context_sha256: Digest
    validation_sha256: Digest
    receipt_sha256: Digest
    work_item_id: Identifier
