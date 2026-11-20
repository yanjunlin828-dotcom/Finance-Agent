"""Independent review feedback, never financial acceptance or a repair grant."""
from decimal import Decimal
from typing import Literal

from pydantic import Field, StrictBool, model_validator
from .research_v2 import V2Model, Digest, PacketIdentity


class SemanticReviewLimits(V2Model):
    mode: Literal['OFFLINE_ONLY']
    maximum_new_calls: int = Field(ge=1, le=1, strict=True)
    maximum_simulated_cost: Decimal = Field(gt=0, allow_inf_nan=False)
    maximum_valid_seconds: int = Field(gt=0, strict=True)
    maximum_request_utf8_bytes: int = Field(gt=0, strict=True)
    maximum_response_utf8_bytes: int = Field(gt=0, strict=True)
    maximum_output_tokens: int = Field(gt=0, strict=True)
    automatic_retry: Literal[False] = False


class SemanticReviewRequest(V2Model):
    contract_revision: Literal['context-semantic-review-request-1'] = 'context-semantic-review-request-1'
    subject_id: Digest
    source_identity: PacketIdentity
    source_receipt_sha256: Digest
    unit_ids: tuple[str, ...] = Field(min_length=1)
    limits: SemanticReviewLimits
    reason: str = Field(min_length=2)

    @model_validator(mode='after')
    def unique_scope(self):
        if any(not s for s in self.unit_ids) or len(set(self.unit_ids)) != len(self.unit_ids):
            raise ValueError('Review requires unique explicit source units')
        return self


class ReviewTextSpan(V2Model):
    text_id: str = Field(min_length=1)
    start: int = Field(ge=0, strict=True)
    end: int = Field(gt=0, strict=True)
    quote: str = Field(min_length=1)

    @model_validator(mode='after')
    def nonempty_span(self):
        if self.end <= self.start or not self.quote.strip():
            raise ValueError('Review citation must select nonempty exact text')
        return self


class SemanticConcern(V2Model):
    category: Literal['UNSUPPORTED_INFERENCE', 'CAUSAL_OVERSTATEMENT', 'STOCK_FLOW_CONFUSION',
        'SPEAKER_CONFUSION', 'QUALIFIER_LOSS', 'CONTRARY_EVIDENCE', 'ANSWER_MISMATCH', 'OTHER_SEMANTIC_RISK']
    target: ReviewTextSpan
    basis: tuple[ReviewTextSpan, ...] = Field(min_length=1)
    explanation: str = Field(min_length=2)
    suggested_action: Literal['RECHECK', 'NARROW_CONCLUSION', 'CHECK_MISSING_MATERIAL']


class SemanticUnitFeedback(V2Model):
    unit_id: str = Field(min_length=1)
    outcome: Literal['CONCERNS', 'NO_CONCERNS_IN_SCOPE', 'UNABLE_TO_REVIEW']
    explanation: str = Field(min_length=2)
    evidence_spans: tuple[ReviewTextSpan, ...]
    concerns: tuple[SemanticConcern, ...]

    @model_validator(mode='after')
    def explicit_outcome(self):
        if self.outcome == 'CONCERNS' and not self.concerns:
            raise ValueError('Concern outcome needs located concerns')
        if self.outcome != 'CONCERNS' and self.concerns:
            raise ValueError('Only CONCERNS may contain concerns')
        if self.outcome == 'NO_CONCERNS_IN_SCOPE' and not self.evidence_spans:
            raise ValueError('No-concern feedback must still cite inspected evidence')
        return self


class SemanticReviewResponse(V2Model):
    wire_contract: Literal['CONTEXT_SEMANTIC_REVIEW_1']
    request_id: Digest
    units: tuple[SemanticUnitFeedback, ...] = Field(min_length=1)


class ReviewQualifierWitness(V2Model):
    source_path: str = Field(min_length=1)
    paragraph_id: str = Field(min_length=1)
    segment_index: int = Field(ge=0,strict=True)
    qualifier_id: str = Field(min_length=1)
    text_sha256: Digest


class SemanticIssueDisposition(V2Model):
    unit_id: str = Field(min_length=1)
    concern_index: int | None = Field(default=None,ge=0,strict=True)
    outcome: Literal['REPAIR_REQUIRED','UNRESOLVED','RECHECKED_NO_CHANGE','ALREADY_QUALIFIED_LIMITATION']
    explanation: str = Field(min_length=2)
    target_spans: tuple[ReviewTextSpan,...] = ()
    basis_spans: tuple[ReviewTextSpan,...] = ()
    qualifier_witnesses: tuple[ReviewQualifierWitness,...] = ()

    @model_validator(mode='after')
    def explicit_evidence(self):
        if self.outcome in {'RECHECKED_NO_CHANGE','ALREADY_QUALIFIED_LIMITATION'} and (not self.target_spans or not self.basis_spans):
            raise ValueError('A nonblocking disposition requires exact target and basis locations')
        if (self.outcome=='ALREADY_QUALIFIED_LIMITATION')!=bool(self.qualifier_witnesses):
            raise ValueError('Only an existing-qualified disposition may and must name written qualifiers')
        if len({w.model_dump_json() for w in self.qualifier_witnesses})!=len(self.qualifier_witnesses):
            raise ValueError('Duplicate written qualifier witnesses')
        return self


class SemanticReviewDisposition(V2Model):
    contract_revision: Literal['context-semantic-disposition-1'] = 'context-semantic-disposition-1'
    stage_id: Digest
    subject_id: Digest
    review_sha256: Digest
    source_identity: PacketIdentity
    authority: Literal['DEVELOPMENT_REVIEW','HUMAN_REGISTERED']
    confirmed: StrictBool
    reason: str = Field(min_length=2)
    issues: tuple[SemanticIssueDisposition,...] = Field(min_length=1)

    @model_validator(mode='after')
    def complete_operator_declaration(self):
        if not self.confirmed or len({(r.unit_id,r.concern_index) for r in self.issues})!=len(self.issues):
            raise ValueError('Disposition requires confirmed unique explicit issue decisions')
        return self
