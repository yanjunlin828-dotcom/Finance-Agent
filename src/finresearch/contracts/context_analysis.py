"""Explicit C4 offline interpretation; historical q1 envelopes stay unchanged.

Canonical q1 financial/graph types are reused, not a q2 execution dispatcher.
The separate envelope tag and packet interpretation bind the new wire.
"""
from typing import Literal
from pydantic import Field, model_validator
from .research_v2 import V2Model, VersionRef, Identifier, Digest, Company
from .context_quality_v2 import ProjectionIdentity, EvidenceUse, SourceRange
from .quality_v1 import AcceptedAnalysisEnvelope
from .derived_amounts import DerivedNumericBinding

WIRE = 'CONTEXT_ANALYSIS_SELECTION_1'
ENVELOPE = 'context_analysis_1'


class FindingBoundary(V2Model):
    company_id: Company
    item_id: Identifier
    finding_ref: VersionRef
    known_facts: tuple[str, ...] = Field(min_length=1)
    unknowns: tuple[str, ...] = ()
    assertion_ceiling: str = Field(min_length=2)
    fact_kind: Literal['DISCLOSURE', 'DETERMINISTIC_CALCULATION', 'PERIOD_END_BALANCE',
                       'COMPANY_EXPLANATION', 'AUDIT_PROCEDURE', 'MECHANISM_HYPOTHESIS']


AttributedSpeaker = Literal['COMPANY', 'AUDITOR', 'UNKNOWN', 'MIXED', 'NOT_APPLICABLE']
FinancialFactType = Literal['DISCLOSURE', 'PERIOD_END_BALANCE', 'AGE_DISTRIBUTION', 'PERIOD_FLOW',
    'COMPANY_EXPLANATION', 'AUDIT_BACKGROUND', 'AUDIT_PROCEDURE', 'AUDIT_OPINION',
    'REGISTERED_CALCULATION', 'MECHANISM_HYPOTHESIS', 'UNCLASSIFIED']


class FindingAttributionSelection(V2Model):
    """Model declarations only; source issuer/class/provenance are program derived."""
    attributed_speaker: AttributedSpeaker
    fact_type: FinancialFactType


class FindingAttribution(FindingAttributionSelection):
    contract_revision: Literal['context_finding_attribution_1'] = 'context_finding_attribution_1'
    source_issuer: Literal['COMPANY', 'AUDITOR', 'UNKNOWN', 'MIXED']
    source_issuers: tuple[Literal['COMPANY', 'AUDITOR', 'UNKNOWN'], ...] = Field(min_length=1)
    source_scope_sha256: Digest
    source_basis: Literal['ADOPTED_DISCLOSURE', 'REGISTERED_NUMERIC_DEPENDENCIES', 'NO_RESOLVED_SOURCE']
    claim_class: Literal['DESCRIPTIVE_RELATION', 'ATTRIBUTED_EXPLANATION', 'MECHANISM_HYPOTHESIS']
    declaration_authority: Literal['MODEL_SELF_NOT_SEMANTIC_CERTIFICATION'] = 'MODEL_SELF_NOT_SEMANTIC_CERTIFICATION'
    semantic_certification: Literal[False] = False


class AttributedFindingBoundary(FindingBoundary):
    attribution: FindingAttribution


class NumericSourceAttribution(FindingAttribution):
    """Program-owned number provenance; never a raw finding selection."""
    contract_revision: Literal['context_number_attribution_1'] = 'context_number_attribution_1'
    source_kind: Literal['OBSERVATION', 'CALCULATION']
    fact_type: Literal['VERIFIED_OBSERVATION', 'REGISTERED_CALCULATION']
    source_basis: Literal['REGISTERED_OBSERVATION_DEPENDENCIES', 'REGISTERED_NUMERIC_DEPENDENCIES']
    attributed_speaker: Literal['NOT_APPLICABLE'] = 'NOT_APPLICABLE'
    claim_class: Literal['DESCRIPTIVE_RELATION'] = 'DESCRIPTIVE_RELATION'
    declaration_authority: Literal['PROGRAM_NOT_SEMANTIC_CERTIFICATION'] = 'PROGRAM_NOT_SEMANTIC_CERTIFICATION'


class DerivedAmountAttribution(NumericSourceAttribution):
    source_kind: Literal['EVIDENCE'] = 'EVIDENCE'
    fact_type: Literal['ADOPTED_EVIDENCE_AMOUNT'] = 'ADOPTED_EVIDENCE_AMOUNT'
    source_basis: Literal['ADOPTED_DISCLOSURE'] = 'ADOPTED_DISCLOSURE'


class ObservationFindingBoundary(FindingBoundary):
    """Internal C4 proof, deliberately absent from all model selection schemas."""
    fact_kind: Literal['VERIFIED_OBSERVATION'] = 'VERIFIED_OBSERVATION'
    leaf_id: Identifier
    evidence_id: Identifier
    observation_ref: VersionRef
    number_source: NumericSourceAttribution
    row_range: SourceRange | None = Field(default=None, exclude_if=lambda value: value is None)
    statement_ref: VersionRef | None = Field(default=None, exclude_if=lambda value: value is None)

    @model_validator(mode='after')
    def one_verified_origin(self):
        if (self.row_range is None) == (self.statement_ref is None):
            raise ValueError('已核金额须且只能绑定一处原表行或结构化报表字段')
        return self


def parse_finding_boundary(value):
    if isinstance(value, (FindingBoundary, AttributedFindingBoundary)):
        return value
    if value.get('fact_kind') == 'VERIFIED_OBSERVATION':
        return ObservationFindingBoundary.model_validate(value)
    model = AttributedFindingBoundary if 'attribution' in value else FindingBoundary
    return model.model_validate(value)


class ContextAcceptance(V2Model):
    artifact_id: Digest
    projection_identity: ProjectionIdentity
    evidence_uses: tuple[EvidenceUse, ...]
    finding_boundaries: tuple[FindingBoundary | AttributedFindingBoundary | ObservationFindingBoundary, ...]
    adoption_report_sha256: Digest
    adoption_report: dict


class DerivedAmountContextAcceptance(ContextAcceptance):
    """Program-owned attachment in the original atomic analysis commit."""
    derived_numeric_bindings: tuple[DerivedNumericBinding, ...]
    planning_leaf_adoption: dict | None = Field(default=None, exclude_if=lambda v: v is None)


class WritingContextAcceptance(DerivedAmountContextAcceptance):
    """New explicit ingress; absent policy retains historical C4/C5 meaning."""
    writing_policy: Literal['context-writing-policy-2']
    writer_fact_bindings: tuple[dict, ...] = ()


class AcceptedContextAnalysisEnvelope(AcceptedAnalysisEnvelope):
    contract_revision: Literal['context_analysis_1'] = ENVELOPE
    context_acceptance: ContextAcceptance | DerivedAmountContextAcceptance | WritingContextAcceptance


DiagnosticStage = Literal['JSON_SYNTAX', 'WIRE_SHAPE', 'REFERENCE_BINDING',
    'DECISION_CONSISTENCY', 'BUSINESS_CONTRACT', 'ADOPTION_COVERAGE',
    'COMMIT_CONFLICT', 'INTERNAL_ERROR']


class DiagnosticIssue(V2Model):
    stage: DiagnosticStage
    code: str = Field(min_length=1)
    json_path: str
    exception_type: str = Field(min_length=1)
    rule_id: str = Field(min_length=1)
    origin: Literal['EXECUTED_CHECK', 'STATIC_INSPECTION'] = 'EXECUTED_CHECK'


class DiagnosticStageResult(V2Model):
    stage: DiagnosticStage
    status: Literal['PASS', 'FAIL', 'NOT_EXECUTED']
    issues: tuple[DiagnosticIssue, ...] = ()


class AnalysisDiagnostics(V2Model):
    """Non-authoritative processing evidence; never an acceptance envelope."""
    contract_revision: Literal['analysis_diagnostics_1'] = 'analysis_diagnostics_1'
    validation_scope: Literal['PRECOMMIT_VALIDATION_ONLY'] = 'PRECOMMIT_VALIDATION_ONLY'
    rules_sha256: Digest
    packet_sha256: Digest
    raw_response_sha256: Digest
    receipt_sha256: Digest
    stages: tuple[DiagnosticStageResult, ...]
    static_issues: tuple[DiagnosticIssue, ...] = ()
    business_accepted: bool
    budget_category: str | None
    evaluation_source: Literal['PROGRAM'] = 'PROGRAM'
    semantic_certification: Literal[False] = False
