"""C5 frozen handoff, deliberately separate from executable q1 author packets."""
from typing import Literal
from pydantic import Field, model_validator
from .research_v2 import V2Model, Identifier, Digest, VersionRef, Company
from .context_quality_v2 import SourceRange
from .metrics import CalculationUnit


class ReviewedWriterFact(V2Model):
    """A finite reviewed categorical statement, not arbitrary author research."""
    fact_id: Identifier
    facet_id: Identifier
    text: str = Field(min_length=2)
    source_terms: tuple[str, ...] = Field(min_length=1)
    required_quote_terms: tuple[str, ...] = Field(default=(), exclude_if=lambda v: not v)
    authority: Literal['DEVELOPMENT_REVIEW', 'HUMAN_REGISTERED']
    review_basis_sha256: Digest


class FrozenWriterFact(ReviewedWriterFact):
    company_id: Company
    item_id: Identifier
    reference_regions: tuple[SourceRange, ...] = Field(min_length=1)
    reference_text_sha256: tuple[Digest, ...] = Field(min_length=1)


class WritingUnit(V2Model):
    company_id: Company
    item_id: Identifier
    parent_requirement_id: Identifier
    question: str
    status: Literal['ANSWERED', 'LIMITED', 'OPEN']
    accepted_commit_id: Identifier
    finding_refs: tuple[VersionRef, ...]
    claim_handles: tuple[str, ...]
    evidence_ids: tuple[str, ...]
    qualifier_ids: tuple[str, ...]
    finding_boundaries: tuple[dict, ...]
    adopted_uses: tuple[dict, ...]
    facet_requirements: tuple[dict, ...]
    incomplete: dict
    explanation: str
    assertion_ceiling: str
    required_calculation_slots: tuple[str, ...]


class ReviewedWritingUnit(WritingUnit):
    evidence_relations: tuple[dict, ...]


class NumberObligation(V2Model):
    obligation_id: Identifier
    company_id: Company
    parent_requirement_id: Identifier
    item_id: Identifier | None = None
    calculation_slot: str
    period: tuple[int, int]
    output_unit: CalculationUnit
    origin: Literal['FROZEN_PROTOCOL', 'FROZEN_ITEM_REQUIREMENT', 'FROZEN_PARENT_TEMPLATE']
    allowed_claim_handles: tuple[str, ...]
    number_slot_ids: tuple[str, ...]
    disposition: Literal['REACHABLE', 'EXPLICIT_NONCOMPARABLE', 'ALLOWED_LIMITED', 'MISSING']
    unusable_refs: tuple[VersionRef, ...] = ()
    unusable_calculations: tuple[dict, ...] = ()
    limited_qualifier_ids: tuple[Identifier, ...] = Field(default=(), exclude_if=lambda v: not v)

    @model_validator(mode='after')
    def limited_without_value(self):
        if (self.disposition == 'ALLOWED_LIMITED') != bool(self.limited_qualifier_ids):
            raise ValueError('A limited number obligation requires its adopted qualifier')
        if self.limited_qualifier_ids and (self.allowed_claim_handles or self.number_slot_ids):
            raise ValueError('A limited number obligation supplies no value')
        return self


class AuthorObligations(V2Model):
    numbers: tuple[NumberObligation, ...]
    item_keys: tuple[str, ...]
    allowed_claim_handles: tuple[str, ...]
    required_boundary_handles: tuple[str, ...]
    allowed_evidence_ids: tuple[str, ...]
    prohibition: Literal['NO_NEW_FACT_CAUSE_SOURCE_OR_COMPARISON'] = 'NO_NEW_FACT_CAUSE_SOURCE_OR_COMPARISON'


class ExplanationObligation(V2Model):
    obligation_id: Identifier
    company_id: Company
    parent_requirement_id: Identifier
    item_id: Identifier
    calculation_slot: str
    calculation_ref: VersionRef
    status: Literal['NEGATIVE_BASE', 'ZERO_DENOMINATOR', 'INCOMPARABLE']
    metric_label: str
    registered_reasons: tuple[dict, ...]
    qualifier_id: Identifier
    allowed_claim_handles: tuple[str, ...] = Field(min_length=1)


class DerivedAmountObligation(V2Model):
    obligation_id: Identifier
    company_id: Company
    parent_requirement_id: Identifier
    item_id: Identifier
    facet_id: Identifier
    rule_id: Identifier
    semantic_id: Identifier
    fiscal_year: Literal[2023, 2024]
    allowed_claim_handles: tuple[str, ...]
    number_slot_ids: tuple[str, ...]
    disposition: Literal['REACHABLE', 'EXPLICIT_LIMITED', 'MISSING']


class ReviewedAuthorObligations(AuthorObligations):
    explanation_policy: Literal['context-author-explanations-1'] = 'context-author-explanations-1'
    explanations: tuple[ExplanationObligation, ...]
    derived_amounts: tuple[DerivedAmountObligation, ...]


class AuthorHandoff(V2Model):
    contract_revision: Literal['context_author_handoff_1'] = 'context_author_handoff_1'
    role: Literal['WRITER'] = 'WRITER'
    input_revision: int = Field(ge=0)
    spec_sha256: Digest
    source_lock_sha256: Digest
    protocol_sha256: Digest
    stop_sha256: Digest
    accepted_commits_sha256: Digest
    writing_units: tuple[WritingUnit | ReviewedWritingUnit, ...]
    obligations: AuthorObligations | ReviewedAuthorObligations
    catalog: dict
    source_directory: dict
    text_directory: dict
    preflight: dict
    semantic_certification: Literal[False] = False


class AuthorProjectionIdentity(V2Model):
    contract_revision: Literal['context_author_projection_1'] = 'context_author_projection_1'
    role: Literal['WRITER'] = 'WRITER'
    input_revision: int = Field(ge=0)
    handoff_sha256: Digest
    archive_sha256: Digest
    obligations_sha256: Digest
    projection_sha256: Digest
    manifest_sha256: Digest
    schema_sha256: Digest
    messages_sha256: Digest
    rules_sha256: Digest
