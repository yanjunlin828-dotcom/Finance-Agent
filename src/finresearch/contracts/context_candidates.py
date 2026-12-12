"""Receipt-bound candidate records; no accepted graph or reusable certificate."""
from typing import Literal
from pydantic import Field, model_validator
from .research_v2 import V2Model, Identifier, Digest, PacketIdentity
from .context_choices import ChoiceResponse
from .context_shared_choices import SharedChoiceResponse, PurposeSharedChoiceResponse
from .metrics import stable_sha256

VERSION = 'context_candidate_record_1'
SHARED_VERSION = 'context_candidate_record_2'
PURPOSE_SHARED_VERSION = 'context_candidate_record_3'


class CandidateBinding(V2Model):
    task_id: Identifier
    identity: PacketIdentity
    context_artifact_id: Digest
    context_sha256: Digest
    source_lock_sha256: Digest
    catalog_sha256: Digest
    receipt_sha256: Digest
    raw_response_sha256: Digest
    rules_sha256: Digest


class CandidateCheck(V2Model):
    json_path: str
    rule: Literal['EXISTING_SELECTION_MEMBERSHIP', 'EXISTING_ACTION_MEMBERSHIP']
    status: Literal['PASS', 'FAIL']
    result: dict | None = None
    error_code: str | None = None

    @model_validator(mode='after')
    def executed_result(self):
        if (self.status == 'PASS') != (self.result is not None) or (self.status == 'FAIL') != (self.error_code is not None):
            raise ValueError('A candidate check must retain its actual result or failure')
        return self


class CandidateUnit(V2Model):
    unit_id: Identifier
    json_path: str
    kind: str
    body_sha256: Digest
    dependencies: tuple[Identifier, ...]
    declared_external_refs: tuple[dict, ...]
    unresolved_declarations: tuple[str, ...]
    selected_source_choice_ids: tuple[str, ...]
    checks: tuple[CandidateCheck, ...]
    business_and_adoption_checks: Literal['NOT_EXECUTED_PER_UNIT'] = 'NOT_EXECUTED_PER_UNIT'
    reuse_authorized: Literal[False] = False


class CandidateRecord(V2Model):
    contract_revision: Literal['context_candidate_record_1'] = VERSION
    authority: Literal['CANDIDATE_ONLY_NOT_ACCEPTANCE'] = 'CANDIDATE_ONLY_NOT_ACCEPTANCE'
    candidate_id: Identifier
    binding: CandidateBinding
    container_state: Literal['BOUND_SHAPE_AND_CATALOG', 'AMBIGUOUS_LOCAL_BINDINGS']
    parsed_response: ChoiceResponse
    units: tuple[CandidateUnit, ...]
    declared_action_targets: dict[str, tuple[Identifier, ...]]
    dependency_scope: Literal['DECLARED_EDGES_NOT_VALIDATED_CLOSURE'] = 'DECLARED_EDGES_NOT_VALIDATED_CLOSURE'
    execution_allowed: Literal[False] = False
    semantic_certification: Literal[False] = False

    @model_validator(mode='after')
    def bound_units(self):
        expected = 'candidate-' + stable_sha256(self.binding.model_dump(mode='json'))[:40]
        ids = {u.unit_id for u in self.units}
        if self.candidate_id != expected or len(ids) != len(self.units):
            raise ValueError('Candidate identities must be unique and receipt-bound')
        if any(not set(u.dependencies) <= ids for u in self.units):
            raise ValueError('Unresolved declarations cannot impersonate candidate dependency edges')
        if self.parsed_response.catalog_sha256 != self.binding.catalog_sha256:
            raise ValueError('Candidate response differs from its bound source catalog')
        return self

    @property
    def digest(self):
        return stable_sha256(self.model_dump(mode='json'))


class SharedCandidateRecord(CandidateRecord):
    """Same candidate-only authority, explicitly bound to the new raw grammar."""
    contract_revision: Literal['context_candidate_record_2'] = SHARED_VERSION
    parsed_response: SharedChoiceResponse
    fact_catalog_sha256: Digest

    @model_validator(mode='after')
    def shared_directory_bound(self):
        if self.parsed_response.fact_catalog_sha256 != self.fact_catalog_sha256:
            raise ValueError('Shared candidate differs from its raw fact directory')
        return self


class PurposeSharedCandidateRecord(SharedCandidateRecord):
    contract_revision: Literal['context_candidate_record_3'] = PURPOSE_SHARED_VERSION
    parsed_response: PurposeSharedChoiceResponse


def parse_candidate_record(raw):
    if raw.get('contract_revision') == PURPOSE_SHARED_VERSION:
        return PurposeSharedCandidateRecord.model_validate(raw)
    if raw.get('contract_revision') == SHARED_VERSION:
        return SharedCandidateRecord.model_validate(raw)
    return CandidateRecord.model_validate(raw)

class CandidateObservation(V2Model):
    contract_revision: Literal['context_candidate_observation_1'] = 'context_candidate_observation_1'
    candidate_id: Identifier
    candidate_sha256: Digest
    diagnostic_sha256: Digest
    authority: Literal['EXECUTION_TRACE_REFERENCE_NOT_REUSABLE_CERTIFICATE'] = 'EXECUTION_TRACE_REFERENCE_NOT_REUSABLE_CERTIFICATE'
    formal_acceptance: Literal['NOT_GRANTED_BY_THIS_RECORD'] = 'NOT_GRANTED_BY_THIS_RECORD'


class CandidateUnitAssessment(V2Model):
    unit_id: Identifier
    json_path: str
    body_sha256: Digest
    status: Literal['PENDING_VALIDATION', 'FAILED_MEMBERSHIP', 'UNRESOLVED_DECLARATIONS',
        'BLOCKED_DEPENDENCY', 'BLOCKED_GRAPH', 'BLOCKED_CONTAINER']
    own_failure_paths: tuple[str, ...]
    own_failure_codes: tuple[str, ...]
    blocking_unit_ids: tuple[Identifier, ...]
    eligible_for_further_validation: bool
    business_and_adoption_checks: Literal['NOT_EXECUTED_PER_UNIT'] = 'NOT_EXECUTED_PER_UNIT'
    binding_freshness: Literal['NOT_EVALUATED_PER_UNIT'] = 'NOT_EVALUATED_PER_UNIT'
    reuse_authorized: Literal[False] = False

    @model_validator(mode='after')
    def pending_is_not_a_pass(self):
        if self.eligible_for_further_validation != (self.status == 'PENDING_VALIDATION'):
            raise ValueError('Only unblocked candidate units can proceed to further validation')
        return self


class CandidateAssessment(V2Model):
    contract_revision: Literal['context_candidate_assessment_1'] = 'context_candidate_assessment_1'
    assessment_id: Identifier
    candidate_id: Identifier
    candidate_sha256: Digest
    rules_sha256: Digest
    units: tuple[CandidateUnitAssessment, ...]
    authority: Literal['ACTUAL_FINITE_CHECK_IMPACT_NOT_BUSINESS_ACCEPTANCE'] = 'ACTUAL_FINITE_CHECK_IMPACT_NOT_BUSINESS_ACCEPTANCE'
    dependency_scope: Literal['DECLARED_EDGES_AND_ACTUAL_MEMBER_CHECKS_ONLY'] = 'DECLARED_EDGES_AND_ACTUAL_MEMBER_CHECKS_ONLY'
    execution_allowed: Literal[False] = False
    reuse_authorized: Literal[False] = False

    @model_validator(mode='after')
    def bound_identity(self):
        expected = 'candidate-assessment-' + stable_sha256({
            'candidate_id': self.candidate_id, 'candidate_sha256': self.candidate_sha256,
            'rules_sha256': self.rules_sha256})[:40]
        ids = {u.unit_id for u in self.units}
        if expected != self.assessment_id or len(ids) != len(self.units):
            raise ValueError('Candidate assessment identity or unit inventory differs')
        if any(not set(u.blocking_unit_ids) <= ids for u in self.units):
            raise ValueError('Assessment blockers must refer to this actual candidate')
        return self
