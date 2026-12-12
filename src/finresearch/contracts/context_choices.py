"""Finite input choices, membership intents and the explicit raw choice reply.

These types grant no execution, finding, adoption, rewrite or budget authority.
Arrays on selection intents are mandatory; omitted decisions are never filled.
"""
from typing import Annotated, Literal

from pydantic import Field, StrictBool, StrictInt, model_validator
from pydantic.json_schema import SkipJsonSchema

from .leaf_analysis import LeafAnswer

from .research_v2 import V2Model, Identifier, Digest, Company, RecordVersion, CalculationSlot
from .metrics import CalculationResult, stable_sha256
from .context_wire import (RecordRef, QuoteAnchor, SourceSliceAnchor, Contribution, Year,
    JudgmentStatus, ClaimClass, Qualifier, Gap, GapRef, MaterialNeed, RelationKind, LocatorIndex)
from .context_analysis import FindingAttributionSelection

CATALOG = 'context-choice-catalog-3'
BOUNDARY_CATALOG = 'context-choice-catalog-4'
INTENT = 'context-choice-intent-1'
COMPILER = 'context-choice-compiler-2'
PURPOSE_POLICY = 'context-adoption-purpose-1'
Lifecycle = RecordVersion.model_fields['lifecycle'].annotation
RecordValidation = RecordVersion.model_fields['validation'].annotation
CalculationStatus = CalculationResult.model_fields['status'].annotation
Action = Literal['KEEP', 'REVISE', 'WITHDRAW']


class ChoiceBinding(V2Model):
    canonical_packet_sha256: Digest
    registry_sha256: Digest
    manifest_sha256: Digest
    construction_sha256: Digest
    fact_catalog_sha256: Digest
    requirement_binding_sha256: Digest
    source_lock_sha256: Digest
    input_revision: Annotated[StrictInt, Field(ge=0)]


class ReferenceChoice(V2Model):
    ref: RecordRef
    lifecycle: Lifecycle
    validation: RecordValidation
    allowed_actions: tuple[Action, ...]


class CalculationChoice(V2Model):
    reference_choice_id: Identifier
    slot: CalculationSlot
    status: CalculationStatus
    comparison_period: tuple[Year, Year] | None
    can_anchor_number: StrictBool


class SourceChoice(V2Model):
    anchor: QuoteAnchor | SourceSliceAnchor
    reference_choice_ids: tuple[Identifier, ...] = Field(min_length=1)
    fiscal_years: tuple[Year, ...]
    issuers: tuple[Literal['COMPANY', 'AUDITOR', 'UNKNOWN'], ...]
    source_ranges_sha256: Digest
    selectable: StrictBool


class SourceGroupChoice(V2Model):
    item_id: Identifier
    facet_id: Identifier
    combination_id: Identifier
    reference_ranges_sha256: Digest
    source_choice_ids: tuple[Identifier, ...]
    range_state: Literal['COVERED', 'MISSING', 'UNKNOWN']
    selectable_as_complete: StrictBool


class RangeCoverage(V2Model):
    """Physical coverage of this facet, never a semantic support verdict."""
    state: Literal['COMPLETE', 'PARTIAL', 'MISSING', 'UNKNOWN']
    complete_group_choice_ids: tuple[Identifier, ...]
    complete_source_choice_ids: tuple[Identifier, ...]
    partial_source_choice_ids: tuple[Identifier, ...]


class FacetChoices(V2Model):
    mandatory: StrictBool
    scope_kind: Literal['FACT', 'TABLE_CONTEXT', 'CLOSED_NOTE', 'COUNTEREVIDENCE']
    selection_state: Literal['INCLUDED', 'NOT_REQUESTED']
    activation_state: str
    allowed_roles: tuple[Contribution, ...]
    group_choice_ids: tuple[Identifier, ...]
    source_choice_ids: tuple[Identifier, ...]
    range_coverage: RangeCoverage | None = Field(default=None, exclude_if=lambda v: v is None)


class ItemChoices(V2Model):
    parent_requirement_id: Identifier
    required_calculations: dict[CalculationSlot, tuple[Identifier, ...]]
    facets: dict[Identifier, FacetChoices]


class ChoiceCatalog(V2Model):
    contract_revision: Literal['context-choice-catalog-2', 'context-choice-catalog-3', 'context-choice-catalog-4'] = CATALOG
    authority: Literal['DELIVERED_CHOICES_NOT_FINDINGS_OR_ADOPTION'] = 'DELIVERED_CHOICES_NOT_FINDINGS_OR_ADOPTION'
    company_id: Company
    binding: ChoiceBinding
    references: dict[Identifier, ReferenceChoice]
    calculations: dict[Identifier, CalculationChoice]
    sources: dict[Identifier, SourceChoice]
    source_groups: dict[Identifier, SourceGroupChoice]
    items: dict[Identifier, ItemChoices]
    semantic_certification: Literal[False] = False

    @model_validator(mode='after')
    def coverage_partition(self):
        for item in self.items.values():
            for facet in item.facets.values():
                coverage = facet.range_coverage
                if self.contract_revision == 'context-choice-catalog-2':
                    if coverage is not None:
                        raise ValueError('Historical catalog cannot acquire a new coverage verdict')
                    continue
                if coverage is None:
                    raise ValueError('New catalog requires explicit facet range coverage')
                if (not set(facet.group_choice_ids) <= set(self.source_groups)
                        or not set(facet.source_choice_ids) <= set(self.sources)):
                    raise ValueError('Coverage refers to a source or group outside the delivered catalog')
                complete, partial = coverage.complete_source_choice_ids, coverage.partial_source_choice_ids
                if (len(set((*complete, *partial))) != len(complete) + len(partial)
                        or set((*complete, *partial)) != set(facet.source_choice_ids)):
                    raise ValueError('Coverage must partition exactly the existing facet sources')
                groups = [self.source_groups[i] for i in facet.group_choice_ids]
                expected = tuple(i for i in facet.group_choice_ids if self.source_groups[i].selectable_as_complete)
                state = ('COMPLETE' if expected else 'UNKNOWN' if not groups or any(g.range_state == 'UNKNOWN' for g in groups)
                         else 'PARTIAL' if facet.source_choice_ids else 'MISSING')
                if coverage.complete_group_choice_ids != expected or coverage.state != state:
                    raise ValueError('Coverage state differs from actual complete groups and partial sources')
        return self

    @property
    def digest(self):
        # Nested dicts are not an authority: consumers must rebuild from C3.
        return stable_sha256(self.model_dump(mode='json'))


class NumberSelection(V2Model):
    calculation_choice_id: Identifier
    purpose: Literal['NUMERIC_FINDING', 'CALCULATION_CONTEXT']


class GroupSelection(V2Model):
    kind: Literal['GROUP']
    group_choice_id: Identifier
    role: Contribution


class SourceSelection(V2Model):
    kind: Literal['SOURCE']
    source_choice_id: Identifier
    facet_id: Identifier | None
    role: Contribution


DisclosureSelection = Annotated[GroupSelection | SourceSelection, Field(discriminator='kind')]


class ItemSelection(V2Model):
    item_id: Identifier
    numbers: tuple[NumberSelection, ...]
    disclosures: tuple[DisclosureSelection, ...]


class CardActionSelection(V2Model):
    """Choose an allowed action; REVISE still needs a later replacement payload."""
    reference_choice_id: Identifier
    action: Action
    reason: str = Field(min_length=2)


class ChoiceIntent(V2Model):
    """Membership-only intent, deliberately not a complete research response."""
    contract_revision: Literal['context-choice-intent-1']
    catalog_sha256: Digest
    items: tuple[ItemSelection, ...]
    card_actions: tuple[CardActionSelection, ...]


# A pure compiler input. No public dispatch is enabled by defining this tag.
WIRE = 'CONTEXT_ANALYSIS_CHOICES_1'


class LocalChoiceRef(V2Model):
    kind: Literal['LOCAL']
    local_id: Identifier


class ExistingChoiceRef(V2Model):
    kind: Literal['EXISTING', 'REVISED']
    reference_choice_id: Identifier


ChoiceRef = Annotated[LocalChoiceRef | ExistingChoiceRef, Field(discriminator='kind')]


class NumberFact(V2Model):
    kind: Literal['NUMBER']
    item_id: Identifier
    calculation_choice_id: Identifier
    purpose: Literal['NUMERIC_FINDING', 'CALCULATION_CONTEXT']
    relevance: str = Field(min_length=2)
    limitations: tuple[str, ...]


class DisclosureFact(V2Model):
    kind: Literal['DISCLOSURE']
    item_id: Identifier
    selection: DisclosureSelection
    relevance: str = Field(min_length=2)
    limitations: tuple[str, ...]


class ReferencedFact(V2Model):
    kind: Literal['FACT_REF']
    ref: ChoiceRef


SelectedFact = Annotated[NumberFact | DisclosureFact | ReferencedFact, Field(discriminator='kind')]


class RelationPurpose(V2Model):
    relation: RelationKind
    explanation: str = Field(min_length=2)
    assertion_ceiling: str = Field(min_length=2)


class FactInput(V2Model):
    fact: SelectedFact
    purpose: RelationPurpose


class ChoiceJudgment(V2Model):
    kind: Literal['JUDGMENT']
    fiscal_year: Year
    statement: str = Field(min_length=2, description='定性推论；数量保留在明确选择的计算/披露事实中。')
    basis_summary: str = Field(min_length=2)
    status: JudgmentStatus
    assertion_ceiling: str = Field(min_length=2)
    limitations: tuple[str, ...] = Field(min_length=1)
    inputs: tuple[FactInput, ...] = Field(min_length=1)
    gap_refs: tuple[GapRef, ...]
    extra_dependencies: tuple[RecordRef, ...]
    answer_item_ids: tuple[Identifier, ...] = Field(min_length=1)
    claim_class: ClaimClass
    qualifier_requirements: tuple[Qualifier, ...]


ChoicePayload = Annotated[NumberFact | DisclosureFact | ChoiceJudgment | Gap, Field(discriminator='kind')]


class ChoiceCreate(V2Model):
    operation: Literal['CREATE']
    local_id: Identifier
    reason: str = Field(min_length=2)
    payload: ChoicePayload


class ChoiceKeep(V2Model):
    operation: Literal['KEEP', 'WITHDRAW']
    reference_choice_id: Identifier
    reason: str = Field(min_length=2)


class ChoiceRevise(V2Model):
    operation: Literal['REVISE']
    reference_choice_id: Identifier
    reason: str = Field(min_length=2)
    payload: ChoicePayload


ChoiceMutation = Annotated[ChoiceCreate | ChoiceKeep | ChoiceRevise, Field(discriminator='operation')]


class InputAdoption(V2Model):
    kind: Literal['INPUT']
    input_index: Annotated[StrictInt, Field(ge=0)]


class ExistingAdoption(V2Model):
    kind: Literal['SELECTION']
    selection: DisclosureSelection


AdoptionChoice = Annotated[InputAdoption | ExistingAdoption, Field(discriminator='kind')]


class ReviewText(V2Model):
    observation: str = Field(min_length=2)
    contribution: Contribution
    effect: str = Field(min_length=2)
    boundary: str = Field(min_length=2)


class OwnedFinding(V2Model):
    ref: ChoiceRef
    review: ReviewText
    unknowns: tuple[str, ...]
    attribution: FindingAttributionSelection | None
    adoptions: tuple[AdoptionChoice, ...]


class OwnedItem(V2Model):
    item_id: Identifier
    # The frozen tree packet enables and requires this field in its own schema.
    leaf_answers: SkipJsonSchema[tuple[LeafAnswer, ...] | None] = Field(default=None, exclude_if=lambda v: v is None)
    status: Literal['ANSWERED', 'LIMITED', 'OPEN']
    findings: tuple[OwnedFinding, ...]
    gap_refs: tuple[GapRef, ...]
    explanation: str = Field(min_length=2)
    limitation_requirements: tuple[Qualifier, ...]


class ChoiceNeedEvaluation(V2Model):
    need_id: Identifier
    status: Literal['SATISFIED', 'LIMITED', 'OPEN']
    findings: tuple[ChoiceRef, ...]
    explanation: str = Field(min_length=2)
    limitations: tuple[str, ...] = Field(min_length=1)
    effect_summary: str = Field(min_length=2)
    not_used_reason: str | None


class ExtraRelation(V2Model):
    judgment: ChoiceRef
    source_reference_choice_id: Identifier
    locator_indexes: tuple[LocatorIndex, ...]
    purpose: RelationPurpose


class ChoiceResponse(V2Model):
    """Explicit compiler input, never a fallback for a legacy bad response."""
    wire_contract: Literal['CONTEXT_ANALYSIS_CHOICES_1']
    contract_revision: Literal['unified_quality_1']
    catalog_sha256: Digest
    reviewed_reference_choice_ids: tuple[Identifier, ...]
    mutations: tuple[ChoiceMutation, ...]
    items: tuple[OwnedItem, ...]
    needs: tuple[MaterialNeed, ...]
    need_evaluations: tuple[ChoiceNeedEvaluation, ...]
    extra_relations: tuple[ExtraRelation, ...]


class PurposeGroupSelection(V2Model):
    kind: Literal['GROUP']
    group_choice_id: Identifier


class PurposeSourceSelection(V2Model):
    kind: Literal['SOURCE']
    source_choice_id: Identifier
    facet_id: Identifier | None


class PurposeAdoption(V2Model):
    """Explicit selection only; per-source role comes from the actual finding."""
    kind: Literal['PURPOSE']
    selection: Annotated[PurposeGroupSelection | PurposeSourceSelection, Field(discriminator='kind')]


class PurposeOwnedFinding(OwnedFinding):
    adoptions: tuple[PurposeAdoption, ...]


class PurposeOwnedItem(OwnedItem):
    findings: tuple[PurposeOwnedFinding, ...]


class PurposeChoiceResponse(ChoiceResponse):
    """Internal shared-policy lowering, not a new default choice wire."""
    items: tuple[PurposeOwnedItem, ...]
