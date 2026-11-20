"""P2 raw selection shapes; no anchor expansion, financial facts or acceptance.

Only the candidate adapter may opt into this wire. Canonical q1 validators still
run after deterministic interpretation. Required arrays carry no defaults.
Integer token checks belong to this backend; the schema extension documents
that extra rule without assuming a provider enforces it.
"""
from typing import Annotated, Literal

from pydantic import Field, StrictBool, StrictInt

from . import research_v2 as r
from . import quality_v1 as q
from .context_analysis import FindingBoundary as AcceptedFindingBoundary, FindingAttributionSelection

WIRE = 'CONTEXT_ANALYSIS_SELECTION_2'
Year = Annotated[StrictInt, Field(ge=2023, le=2024)]
PositiveInteger = Annotated[StrictInt, Field(gt=0)]
LocatorIndex = Annotated[StrictInt, Field(ge=0)]
# Reuse declared vocabularies, not canonical after-validators or defaults.
ClaimClass = q.JudgmentQuality.model_fields['claim_class'].annotation
JudgmentStatus = r.JudgmentRecord.model_fields['status'].annotation
GapStatus = r.GapRecord.model_fields['status'].annotation
NeedKind = r.MaterialNeed.model_fields['kind'].annotation
RelationKind = r.EvidenceRelation.model_fields['relation'].annotation
Contribution = q.FindingReview.model_fields['contribution'].annotation
ReasonCode = q.QualifierRequirement.model_fields['reason_code'].annotation
FactKind = AcceptedFindingBoundary.model_fields['fact_kind'].annotation


class RecordRef(r.V2Model):
    record_id: r.Identifier
    version: PositiveInteger
    kind: r.RecordKind


class MutableRef(RecordRef):
    kind: Literal['PHENOMENON', 'JUDGMENT', 'GAP']


class FindingRef(RecordRef):
    kind: Literal['PHENOMENON', 'JUDGMENT']


class PhenomenonRef(RecordRef):
    kind: Literal['PHENOMENON']


class JudgmentRef(RecordRef):
    kind: Literal['JUDGMENT']


class GapRef(RecordRef):
    kind: Literal['GAP']


class SourceRef(RecordRef):
    kind: Literal['EVIDENCE', 'OBSERVATION', 'CALCULATION']


class EvidenceRef(RecordRef):
    kind: Literal['EVIDENCE']


class CalculationRef(RecordRef):
    kind: Literal['CALCULATION']


class CalculationAnchor(r.V2Model):
    calculation_ref: CalculationRef


class QuoteAnchor(r.V2Model):
    quote_id: r.Identifier


class SourceSliceAnchor(r.V2Model):
    source_slice_id: r.Identifier


class Phenomenon(r.V2Model):
    kind: Literal['PHENOMENON']
    company_id: r.Company
    fiscal_year: Year
    relevance: str = Field(min_length=2)
    limitations: tuple[str, ...]


class NumericPhenomenon(Phenomenon):
    phenomenon_type: Literal['NUMERIC']
    anchor: CalculationAnchor


class DisclosurePhenomenon(Phenomenon):
    phenomenon_type: Literal['DISCLOSURE']
    anchor: QuoteAnchor | SourceSliceAnchor


PhenomenonPayload = Annotated[NumericPhenomenon | DisclosurePhenomenon, Field(discriminator='phenomenon_type')]


class Qualifier(r.V2Model):
    reason_code: ReasonCode
    detail: str = Field(min_length=2)
    refs: tuple[RecordRef, ...]


class Judgment(r.V2Model):
    kind: Literal['JUDGMENT']
    company_id: r.Company
    fiscal_year: Year
    statement: str = Field(min_length=2)
    basis_summary: str = Field(min_length=2)
    status: JudgmentStatus
    assertion_ceiling: str = Field(min_length=2)
    limitations: tuple[str, ...] = Field(min_length=1)
    phenomenon_refs: tuple[PhenomenonRef, ...] = Field(min_length=1)
    gap_refs: tuple[GapRef, ...]
    dependencies: tuple[RecordRef, ...] = Field(min_length=1)
    answer_item_ids: tuple[r.Identifier, ...] = Field(min_length=1)
    claim_class: ClaimClass
    qualifier_requirements: tuple[Qualifier, ...]


class Gap(r.V2Model):
    kind: Literal['GAP']
    company_id: r.Company
    fiscal_year: Year
    question: str = Field(min_length=2)
    importance_reason: str = Field(min_length=2)
    completion_condition: str = Field(min_length=2)
    status: GapStatus
    attempted_action_ids: tuple[r.Identifier, ...]
    resolution_refs: tuple[RecordRef, ...]
    resolution_evaluation: str | None
    dependencies: tuple[RecordRef, ...]
    affected_record_ids: tuple[r.Identifier, ...]
    answer_requirement_ids: tuple[r.Identifier, ...]


ModelPayload = Annotated[PhenomenonPayload | Judgment | Gap, Field(discriminator='kind')]


class Mutation(r.V2Model):
    reason: str = Field(min_length=2)


class CreateMutation(Mutation):
    operation: Literal['CREATE']
    local_id: r.Identifier
    payload: ModelPayload
    target: None = None


class KeepMutation(Mutation):
    operation: Literal['KEEP']
    target: MutableRef
    local_id: None = None
    payload: None = None


class ReviseMutation(Mutation):
    operation: Literal['REVISE']
    target: MutableRef
    payload: ModelPayload
    local_id: None = None


class WithdrawMutation(KeepMutation):
    operation: Literal['WITHDRAW']


RecordMutation = Annotated[CreateMutation | KeepMutation | ReviseMutation | WithdrawMutation,
                           Field(discriminator='operation')]


class EvidenceRelation(r.V2Model):
    judgment_ref: JudgmentRef
    source_ref: SourceRef
    source_fact_ref: PhenomenonRef | None = Field(default=None, exclude_if=lambda v: v is None)
    locator_indexes: tuple[LocatorIndex, ...]
    relation: RelationKind
    explanation: str = Field(min_length=2)
    assertion_ceiling: str = Field(min_length=2)
    evaluation_source: Literal['MODEL_SELF'] = 'MODEL_SELF'


class MaterialNeed(r.V2Model):
    local_id: r.Identifier
    company_id: r.Company
    kind: NeedKind
    fiscal_year: Year | None = None
    metric_id: r.Metric | None = None
    formula_id: r.Formula | None = None
    calculation_slot: r.CalculationSlot | None = None
    query: str | None = Field(default=None, max_length=300)
    locator_ref: EvidenceRef | None = None
    purpose: str = Field(min_length=2)
    target_refs: tuple[RecordRef, ...]
    answer_requirement_ids: tuple[r.Identifier, ...]
    answer_item_ids: tuple[r.Identifier, ...]
    mandatory: StrictBool
    completion_condition: str = Field(min_length=2)
    priority_reason: str = Field(min_length=2)
    origin: Literal['ANALYSIS_GAP']


class Proposal(r.V2Model):
    reviewed_refs: tuple[RecordRef, ...]
    mutations: tuple[RecordMutation, ...]
    relations: tuple[EvidenceRelation, ...]
    needs: tuple[MaterialNeed, ...]


class FindingReview(r.V2Model):
    finding_ref: FindingRef
    observation: str = Field(min_length=2)
    contribution: Contribution
    effect: str = Field(min_length=2)
    boundary: str = Field(min_length=2)


class AnswerItemEvaluation(r.V2Model):
    company_id: r.Company
    item_id: r.Identifier
    status: Literal['ANSWERED', 'LIMITED', 'OPEN']
    finding_refs: tuple[FindingRef, ...]
    finding_reviews: tuple[FindingReview, ...]
    gap_refs: tuple[GapRef, ...]
    explanation: str = Field(min_length=2)
    limitation_requirements: tuple[Qualifier, ...]
    evaluation_source: Literal['MODEL_SELF'] = 'MODEL_SELF'


class NeedEvaluationQuality(r.V2Model):
    need_id: r.Identifier
    status: Literal['SATISFIED', 'LIMITED', 'OPEN']
    finding_refs: tuple[FindingRef, ...]
    explanation: str = Field(min_length=2)
    limitations: tuple[str, ...] = Field(min_length=1)
    effect_summary: str = Field(min_length=2)
    not_used_reason: str | None = None
    evaluation_source: Literal['MODEL_SELF'] = 'MODEL_SELF'


class EvidenceUse(r.V2Model):
    company_id: r.Company
    item_id: r.Identifier
    finding_ref: FindingRef
    facet_ids: tuple[r.Identifier, ...]
    quote_ids: tuple[r.Identifier, ...]
    source_slice_ids: tuple[r.Identifier, ...]
    role: Contribution
    explanation: str = Field(min_length=2)


class FindingBoundary(r.V2Model):
    company_id: r.Company
    item_id: r.Identifier
    finding_ref: FindingRef
    unknowns: tuple[str, ...]
    fact_kind: FactKind
    attribution: FindingAttributionSelection


class ContextAnalysisWire(r.V2Model):
    model_config = {'json_schema_extra': {
        'x-raw-integer-token-rule': 'JSON_INTEGER_NOT_BOOL_FLOAT_OR_STRING',
        'x-validation-scope': 'RAW_SHAPE_ONLY_REFERENCES_AND_BUSINESS_CHECKED_LATER'}}
    wire_contract: Literal['CONTEXT_ANALYSIS_SELECTION_2']
    contract_revision: Literal['unified_quality_1']
    proposal: Proposal
    answer_item_evaluations: tuple[AnswerItemEvaluation, ...]
    need_evaluations: tuple[NeedEvaluationQuality, ...]
    evidence_uses: tuple[EvidenceUse, ...]
    finding_boundaries: tuple[FindingBoundary, ...]
