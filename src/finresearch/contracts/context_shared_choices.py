"""Opt-in shared-fact candidate grammar; original C4 owns final acceptance."""
from typing import Annotated, Literal
from pydantic import Field
from .research_v2 import V2Model, Identifier, Digest
from .context_choices import (
    LocalChoiceRef, ExistingChoiceRef, ChoiceKeep, ChoiceJudgment, OwnedFinding,
    OwnedItem, ChoiceNeedEvaluation, ChoiceResponse, ExtraRelation, ExistingAdoption,
    RelationPurpose, Gap, MaterialNeed)
from .context_analysis import FindingAttributionSelection
from .metrics import stable_sha256

WIRE = 'CONTEXT_ANALYSIS_CHOICES_2'
COMPILER = 'context-shared-fact-compiler-1'
CATALOG = 'context-shared-fact-catalog-1'
PURPOSE_COMPILER = 'context-shared-fact-compiler-2'


class SharedFactChoice(V2Model):
    kind: Literal['NUMBER', 'SOURCE']
    canonical_choice_id: str
    alias_choice_ids: tuple[str, ...] = Field(min_length=1)
    exact_identity_sha256: Digest


class SharedFactCatalog(V2Model):
    contract_revision: Literal['context-shared-fact-catalog-1'] = CATALOG
    canonical_catalog_sha256: Digest
    canonical_packet_sha256: Digest
    choices: dict[Identifier, SharedFactChoice]
    authority: Literal['SYMBOLS_OVER_EXISTING_DELIVERY_NOT_NEW_EVIDENCE'] = 'SYMBOLS_OVER_EXISTING_DELIVERY_NOT_NEW_EVIDENCE'
    execution_allowed: Literal[False] = False
    semantic_certification: Literal[False] = False

    @property
    def digest(self):
        return stable_sha256(self.model_dump(mode='json'))


class CreateSharedFact(V2Model):
    operation: Literal['CREATE']
    item_id: Identifier
    numeric_purpose: Literal['NUMERIC_FINDING', 'CALCULATION_CONTEXT'] | None
    relevance: str = Field(min_length=2)
    limitations: tuple[str, ...]


class ReviseSharedFact(CreateSharedFact):
    operation: Literal['REVISE']
    reference_choice_id: Identifier


SharedFactDefinition = Annotated[CreateSharedFact | ReviseSharedFact, Field(discriminator='operation')]


class SharedFactRef(V2Model):
    kind: Literal['FACT']
    fact_choice_id: Identifier


class ExistingSharedFactRef(V2Model):
    kind: Literal['FACT_REF']
    ref: ExistingChoiceRef


class SharedFactInput(V2Model):
    fact: Annotated[SharedFactRef | ExistingSharedFactRef, Field(discriminator='kind')]
    purpose: RelationPurpose


class SharedJudgment(ChoiceJudgment):
    inputs: tuple[SharedFactInput, ...] = Field(min_length=1)


SharedPayload = Annotated[SharedJudgment | Gap, Field(discriminator='kind')]


class SharedCreate(V2Model):
    operation: Literal['CREATE']
    local_id: Identifier
    reason: str = Field(min_length=2)
    payload: SharedPayload


class SharedRevise(V2Model):
    operation: Literal['REVISE']
    reference_choice_id: Identifier
    reason: str = Field(min_length=2)
    payload: SharedPayload


class SharedAttribution(FindingAttributionSelection):
    # Numeric attribution is already program-owned in the original compiler;
    # a non-null declaration can never legally claim REGISTERED_CALCULATION.
    fact_type: Literal['DISCLOSURE', 'PERIOD_END_BALANCE', 'AGE_DISTRIBUTION', 'PERIOD_FLOW',
        'COMPANY_EXPLANATION', 'AUDIT_BACKGROUND', 'AUDIT_PROCEDURE', 'AUDIT_OPINION',
        'MECHANISM_HYPOTHESIS', 'UNCLASSIFIED']


SharedFindingRef = Annotated[LocalChoiceRef | ExistingChoiceRef | SharedFactRef, Field(discriminator='kind')]


class SharedOwnedFinding(OwnedFinding):
    ref: SharedFindingRef
    attribution: SharedAttribution | None
    # Facts are context-only definitions. Adoption requires a separate explicit
    # item/facet/group/role selection; a definition does not choose these roles.
    adoptions: tuple[ExistingAdoption, ...]


class SharedOwnedItem(OwnedItem):
    findings: tuple[SharedOwnedFinding, ...]


class SharedNeedEvaluation(ChoiceNeedEvaluation):
    findings: tuple[SharedFindingRef, ...]


class SharedChoiceResponse(ChoiceResponse):
    wire_contract: Literal['CONTEXT_ANALYSIS_CHOICES_2']
    fact_catalog_sha256: Digest
    source_facts: dict[Identifier, SharedFactDefinition]
    mutations: tuple[Annotated[SharedCreate | SharedRevise | ChoiceKeep, Field(discriminator='operation')], ...]
    items: tuple[SharedOwnedItem, ...]
    needs: tuple[MaterialNeed, ...]
    need_evaluations: tuple[SharedNeedEvaluation, ...]
    extra_relations: tuple[ExtraRelation, ...]


from .context_choices import PurposeAdoption, PURPOSE_POLICY


class PurposeSharedOwnedFinding(SharedOwnedFinding):
    adoptions: tuple[PurposeAdoption, ...]


class PurposeSharedOwnedItem(SharedOwnedItem):
    findings: tuple[PurposeSharedOwnedFinding, ...]


class PurposeSharedChoiceResponse(SharedChoiceResponse):
    items: tuple[PurposeSharedOwnedItem, ...]


def shared_response_model(context):
    """Select only the program-frozen combination, never a model's own flag."""
    policy = (context.get('analysis_ingress') or {}).get('adoption_policy')
    if policy not in {None, PURPOSE_POLICY}:
        raise ValueError('Unknown frozen adoption policy')
    return PurposeSharedChoiceResponse if policy == PURPOSE_POLICY else SharedChoiceResponse
