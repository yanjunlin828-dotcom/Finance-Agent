"""Explicit C1 contracts. No dispatch/default change and no LIVE authority implied."""
from decimal import Decimal
from datetime import date
import hashlib
from typing import Literal

from pydantic import Field, model_validator

from .research_v2 import V2Model, Identifier, Digest, Company, VersionRef, CalculationSlot

REVISION = 'unified_quality_2'


class SourceRange(V2Model):
    source_ref: VersionRef
    document_id: Identifier
    document_sha256: Digest
    snapshot_id: Identifier
    locator_index: int = Field(ge=0, strict=True)
    pdf_page: int = Field(gt=0, strict=True)
    start: int = Field(ge=0, strict=True)
    end: int = Field(gt=0, strict=True)

    @model_validator(mode='after')
    def exact_range(self):
        if self.source_ref.kind != 'EVIDENCE' or self.end <= self.start:
            raise ValueError('Source range requires evidence and an ordered half-open interval')
        return self


class EvidenceFacet(V2Model):
    facet_id: Identifier
    description: str = Field(min_length=2)
    alternatives: tuple[tuple[SourceRange, ...], ...] = ()
    mandatory: bool = True
    activation_condition: str | None = Field(default=None, min_length=2)
    scope_kind: Literal['FACT', 'TABLE_CONTEXT', 'CLOSED_NOTE', 'COUNTEREVIDENCE']
    boundary_authority: Literal['UNKNOWN', 'DEVELOPMENT_REVIEW', 'HUMAN_REGISTERED', 'PROTOCOL'] = 'UNKNOWN'

    @model_validator(mode='after')
    def alternatives_are_explicit(self):
        if any(not group for group in self.alternatives):
            raise ValueError('An equivalent range group cannot be empty')
        if self.scope_kind == 'CLOSED_NOTE' and self.boundary_authority == 'UNKNOWN' and self.alternatives:
            raise ValueError('Unknown note boundaries cannot be declared closed')
        if self.mandatory and self.activation_condition is not None:
            raise ValueError('Conditional evidence must explicitly be optional until activated')
        return self


class QuestionEvidenceRequirement(V2Model):
    requirement_id: Identifier
    company_id: Company
    item_id: Identifier
    facets: tuple[EvidenceFacet, ...] = ()
    required_calculation_slots: tuple[CalculationSlot, ...] = ()
    assertion_ceiling: str = Field(min_length=2)
    confirmed: bool = False
    authority: Literal['DEVELOPMENT_REVIEW', 'HUMAN_REGISTERED', 'PROTOCOL']

    @model_validator(mode='after')
    def unique_requirements(self):
        if len({f.facet_id for f in self.facets}) != len(self.facets):
            raise ValueError('Duplicate evidence facet')
        if len(set(self.required_calculation_slots)) != len(self.required_calculation_slots):
            raise ValueError('Duplicate required calculation')
        return self


class EvidenceUse(V2Model):
    company_id: Company
    item_id: Identifier
    finding_ref: VersionRef
    facet_ids: tuple[Identifier, ...]
    quote_ids: tuple[Identifier, ...] = ()
    source_slice_ids: tuple[Identifier, ...] = ()
    role: Literal['DESCRIBE', 'SUPPORT', 'WEAKEN', 'CONTRADICT', 'CONTEXT']
    explanation: str = Field(min_length=2)

    @model_validator(mode='after')
    def finding_type(self):
        if self.finding_ref.kind not in {'PHENOMENON', 'JUDGMENT'}:
            raise ValueError('Evidence use must bind an actual finding')
        return self


class ProjectionIdentity(V2Model):
    contract_revision: Literal['unified_quality_2'] = REVISION
    role: Literal['ANALYSIS', 'WRITER']
    input_revision: int = Field(ge=0)
    canonical_packet_sha256: Digest
    requirements_sha256: Digest
    projection_sha256: Digest
    delivered_manifest_sha256: Digest
    schema_sha256: Digest
    messages_sha256: Digest
    selection_rules_sha256: Digest


class BatchPolicy(V2Model):
    batch_id: Identifier
    mode: Literal['OFFLINE_SIMULATED', 'LIVE']
    currency_limit: Decimal | None = Field(default=None, gt=0)
    maximum_calls: int | None = Field(default=None, gt=0, strict=True)
    maximum_consecutive_failures: int | None = Field(default=None, gt=0, strict=True)
    authorization_reference: str | None = None

    @model_validator(mode='after')
    def explicit_authorization(self):
        if self.mode == 'LIVE' and (self.currency_limit is None or self.maximum_calls is None
                or self.maximum_consecutive_failures is None or not self.authorization_reference):
            raise ValueError('LIVE batch requires explicit amount, call/failure limits and authorization')
        return self


class SourceSlice(V2Model):
    """Derived exact text, not a new source. Origin preserves the reviewed version.

    Page coordinates let a later verified excerpt cover the same physical text
    without pretending it has the original task-local record identity.
    """
    origin: SourceRange
    company_id: Company
    fiscal_year: Literal[2023, 2024]
    document_published_on: date
    line_start: int = Field(ge=1, strict=True)
    column_start: int = Field(ge=0, strict=True)
    text: str = Field(min_length=1)
    text_sha256: Digest
    issuer: Literal['COMPANY', 'AUDITOR', 'UNKNOWN']

    @model_validator(mode='after')
    def exact_text(self):
        if (self.origin.end - self.origin.start != len(self.text)
                or hashlib.sha256(self.text.encode('utf-8')).hexdigest() != self.text_sha256):
            raise ValueError('SourceSlice text/hash/character extent mismatch')
        return self


class EvidenceRegistry(V2Model):
    """Frozen, recomputable requirement view; never authorizes a model call."""
    schema_version: Literal[2] = 2
    canonical_packet_sha256: Digest
    goal_sha256: Digest
    requirements: tuple[QuestionEvidenceRequirement, ...]
    slices: tuple[SourceSlice, ...]

    @model_validator(mode='after')
    def exact_bindings(self):
        pairs = [(r.company_id, r.item_id) for r in self.requirements]
        ids = [r.requirement_id for r in self.requirements]
        if len(set(pairs)) != len(pairs) or len(set(ids)) != len(ids):
            raise ValueError('Registry company/item and requirement IDs must be unique')
        expected = {r.model_dump_json() for q in self.requirements for f in q.facets
                    for alternative in f.alternatives for r in alternative}
        origins = [s.origin.model_dump_json() for s in self.slices]
        if len(set(origins)) != len(origins) or set(origins) != expected:
            raise ValueError('Registry must bind every reviewed range exactly once')
        by_origin = {s.origin.model_dump_json(): s for s in self.slices}
        for requirement in self.requirements:
            if any(by_origin[r.model_dump_json()].company_id != requirement.company_id
                   for f in requirement.facets for a in f.alternatives for r in a):
                raise ValueError('Registered requirement range crosses company')
        return self


class CompletenessAssessment(V2Model):
    source_ranges: Literal['VALID', 'INVALID']
    table_context: Literal['COVERED', 'MISSING', 'UNKNOWN', 'NOT_APPLICABLE']
    note_closure: Literal['COVERED', 'MISSING', 'UNKNOWN', 'NOT_APPLICABLE']
    structural_coverage: bool
    semantic_certification: Literal[False] = False
