"""P3 frozen activation definitions and separate current evaluation artifacts.

These program-side contracts grant no model authority and change no legacy
EvidenceFacet or raw response shape. Persistence/consumer binding is separate.
"""
from typing import Annotated, Literal

from pydantic import Field, StrictBool, StrictInt, model_validator

from .research_v2 import V2Model, Company, Identifier, Digest
from .metrics import stable_sha256

ClaimClass = Literal['DESCRIPTIVE_RELATION', 'ATTRIBUTED_EXPLANATION', 'MECHANISM_HYPOTHESIS']
ReviewAuthority = Literal['PROTOCOL', 'DEVELOPMENT_REVIEW', 'HUMAN_REGISTERED']
Trigger = Literal['ALWAYS', 'ITEM_JUDGMENT_CLASS', 'UNRESOLVED']
FindingKey = tuple[Identifier, Annotated[StrictInt, Field(gt=0)], Literal['JUDGMENT']]


class ReviewedFacetRule(V2Model):
    company_id: Company
    item_id: Identifier
    facet_id: Identifier
    trigger: Literal['ALWAYS', 'ITEM_JUDGMENT_CLASS']
    claim_classes: tuple[ClaimClass, ...]
    authority: ReviewAuthority
    confirmed: StrictBool
    review_basis_sha256: Digest
    explanation: str = Field(min_length=2)

    @model_validator(mode='after')
    def executable_review(self):
        if (not self.confirmed or len(set(self.claim_classes)) != len(self.claim_classes)
                or (self.trigger == 'ITEM_JUDGMENT_CLASS') != bool(self.claim_classes)):
            raise ValueError('Activation rule needs a confirmed, unambiguous typed predicate')
        return self


class FacetActivationDefinition(V2Model):
    company_id: Company
    item_id: Identifier
    facet_id: Identifier
    mandatory: StrictBool
    activation_condition: str | None
    trigger: Trigger
    claim_classes: tuple[ClaimClass, ...]
    authority: ReviewAuthority | Literal['FROZEN_MANDATORY', 'UNRESOLVED_FROZEN_DECLARATION']
    review_basis_sha256: Digest | None

    @model_validator(mode='after')
    def definition_authority(self):
        if (len(set(self.claim_classes)) != len(self.claim_classes)
                or (self.trigger == 'ITEM_JUDGMENT_CLASS') != bool(self.claim_classes)):
            raise ValueError('Activation definition has inconsistent predicate classes')
        if self.mandatory:
            if (self.trigger != 'ALWAYS' or self.authority != 'FROZEN_MANDATORY'
                    or self.review_basis_sha256 is not None):
                raise ValueError('Mandatory frozen facets cannot be conditionally disabled')
        elif self.trigger == 'UNRESOLVED':
            if self.authority != 'UNRESOLVED_FROZEN_DECLARATION' or self.review_basis_sha256 is not None:
                raise ValueError('Unresolved text cannot acquire a fabricated review authority')
        elif self.authority not in {'PROTOCOL', 'DEVELOPMENT_REVIEW', 'HUMAN_REGISTERED'} or self.review_basis_sha256 is None:
            raise ValueError('Executable optional activation requires its actual reviewed rule')
        return self


class FacetActivationPlan(V2Model):
    contract_revision: Literal['context_activation_definitions_1'] = 'context_activation_definitions_1'
    spec_sha256: Digest
    goal_sha256: Digest
    source_lock_sha256: Digest
    registry_sha256: Digest
    definitions: tuple[FacetActivationDefinition, ...]

    @model_validator(mode='after')
    def unique(self):
        keys = [(d.company_id, d.item_id, d.facet_id) for d in self.definitions]
        if len(set(keys)) != len(keys):
            raise ValueError('Duplicate frozen activation definition')
        return self

    @property
    def digest(self):
        return stable_sha256(self.model_dump(mode='json'))


class FacetActivationResult(V2Model):
    company_id: Company
    item_id: Identifier
    facet_id: Identifier
    trigger: Trigger
    state: Literal['ACTIVE', 'INACTIVE', 'UNKNOWN', 'PENDING_RECHECK']
    triggered_keys: tuple[FindingKey, ...]
    reason: Literal['FROZEN_MANDATORY', 'REVIEWED_ALWAYS', 'CURRENT_JUDGMENT_CLASS',
                    'STALE_JUDGMENT_REQUIRES_RECHECK', 'NO_MATCHING_JUDGMENT_CLASS', 'NO_EXECUTABLE_REVIEWED_RULE']

    @model_validator(mode='after')
    def truthful_state(self):
        if len(set(self.triggered_keys)) != len(self.triggered_keys):
            raise ValueError('Duplicate activation trigger finding')
        if self.trigger == 'UNRESOLVED':
            valid = self.state == 'UNKNOWN' and not self.triggered_keys and self.reason == 'NO_EXECUTABLE_REVIEWED_RULE'
        elif self.trigger == 'ALWAYS':
            valid = self.state == 'ACTIVE' and not self.triggered_keys and self.reason in {'FROZEN_MANDATORY', 'REVIEWED_ALWAYS'}
        elif self.state == 'ACTIVE':
            valid = bool(self.triggered_keys) and self.reason == 'CURRENT_JUDGMENT_CLASS'
        elif self.state == 'PENDING_RECHECK':
            valid = bool(self.triggered_keys) and self.reason == 'STALE_JUDGMENT_REQUIRES_RECHECK'
        else:
            valid = self.state == 'INACTIVE' and not self.triggered_keys and self.reason == 'NO_MATCHING_JUDGMENT_CLASS'
        if not valid:
            raise ValueError('Activation result state does not match its executed predicate')
        return self


class ActivationFinding(V2Model):
    company_id: Company
    item_id: Identifier
    finding_key: FindingKey
    claim_class: ClaimClass
    lifecycle: Literal['CURRENT', 'STALE']


class FacetActivationSnapshot(V2Model):
    contract_revision: Literal['context_activation_snapshot_1'] = 'context_activation_snapshot_1'
    definitions_sha256: Digest
    registry_sha256: Digest
    input_revision: Annotated[StrictInt, Field(ge=0)]
    canonical_packet_sha256: Digest
    response_sha256: Digest | None
    finding_namespace: Literal['PACKET_HEADS', 'ACCEPTED_RESPONSE']
    findings_sha256: Digest
    results: tuple[FacetActivationResult, ...]
    authority: Literal['PROGRAM_EVALUATED_TYPED_FROZEN_RULES'] = 'PROGRAM_EVALUATED_TYPED_FROZEN_RULES'
    semantic_certification: Literal[False] = False

    @model_validator(mode='after')
    def own_identity(self):
        if (self.finding_namespace == 'PACKET_HEADS') != (self.response_sha256 is None):
            raise ValueError('Activation snapshot must bind its actual evaluation view')
        keys = [(r.company_id, r.item_id, r.facet_id) for r in self.results]
        if len(set(keys)) != len(keys):
            raise ValueError('Duplicate current activation result')
        return self

    @property
    def digest(self):
        return stable_sha256(self.model_dump(mode='json'))
