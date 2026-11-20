"""Explicit cross-task candidate lineage, never a merged supplier receipt."""
from typing import Literal
from pydantic import Field, model_validator
from .research_v2 import V2Model, Identifier, Digest
from .context_candidates import CandidateBinding
from .metrics import stable_sha256

VERSION = 'context_candidate_revision_1'
REQUEST = 'context_candidate_revision_request_1'


class RevisionCandidate(V2Model):
    run_sha256: Digest
    candidate_id: Identifier
    candidate_sha256: Digest
    candidate_record: Literal['context_candidate_record_1', 'context_candidate_record_2', 'context_candidate_record_3']
    binding: CandidateBinding


class RevisionChange(V2Model):
    operation: Literal['UNCHANGED', 'REPLACE', 'ADD', 'REMOVE']
    before_unit_id: Identifier | None
    after_unit_id: Identifier | None
    reason: str = Field(min_length=2)

    @model_validator(mode='after')
    def explicit_sides(self):
        required = {'UNCHANGED': (True, True), 'REPLACE': (True, True),
                    'ADD': (False, True), 'REMOVE': (True, False)}[self.operation]
        if (self.before_unit_id is not None, self.after_unit_id is not None) != required:
            raise ValueError('Revision operation requires its exact explicit before/after sides')
        return self


class CandidateRevisionRequest(V2Model):
    contract_revision: Literal['context_candidate_revision_request_1'] = REQUEST
    parent: RevisionCandidate
    child: RevisionCandidate
    changes: tuple[RevisionChange, ...]
    declaration_origin: Literal['CONTROLLER_POST_RECEIPT_AUDIT'] = 'CONTROLLER_POST_RECEIPT_AUDIT'

    @model_validator(mode='after')
    def distinct_new_task(self):
        if (self.parent.run_sha256 == self.child.run_sha256
                or self.parent.binding.identity == self.child.binding.identity
                or self.parent.candidate_id == self.child.candidate_id):
            raise ValueError('A candidate revision requires a distinct new task and receipt identity')
        before = [c.before_unit_id for c in self.changes if c.before_unit_id is not None]
        after = [c.after_unit_id for c in self.changes if c.after_unit_id is not None]
        if len(before) != len(set(before)) or len(after) != len(set(after)):
            raise ValueError('Revision units may be accounted for only once')
        return self


class RevisionOrigin(V2Model):
    candidate_id: Identifier
    unit_id: Identifier
    json_path: str
    body_sha256: Digest


class RevisionUnitLineage(V2Model):
    # The body ALWAYS comes from the child's own raw receipt. An unchanged
    # parent link documents a comparison, not borrowing or reuse permission.
    origin: RevisionOrigin
    operation: Literal['UNCHANGED', 'REPLACE', 'ADD']
    parent_origin: RevisionOrigin | None
    superseded_parent_root: Identifier | None
    declared_dependency_recheck_required: bool
    binding_freshness: Literal['NOT_EVALUATED_PER_UNIT'] = 'NOT_EVALUATED_PER_UNIT'
    business_and_adoption_checks: Literal['NOT_EXECUTED_PER_UNIT'] = 'NOT_EXECUTED_PER_UNIT'
    reuse_authorized: Literal[False] = False


class CandidateRevisionRecord(V2Model):
    contract_revision: Literal['context_candidate_revision_1'] = VERSION
    revision_id: Identifier
    request: CandidateRevisionRequest
    units: tuple[RevisionUnitLineage, ...]
    declared_affected_parent_unit_ids: tuple[Identifier, ...]
    declared_affected_child_unit_ids: tuple[Identifier, ...]
    authority: Literal['CROSS_CANDIDATE_LINEAGE_ONLY_NOT_ACCEPTANCE'] = 'CROSS_CANDIDATE_LINEAGE_ONLY_NOT_ACCEPTANCE'
    impact_scope: Literal['DECLARED_EDGES_NOT_VALIDATED_BUSINESS_DEPENDENCIES'] = 'DECLARED_EDGES_NOT_VALIDATED_BUSINESS_DEPENDENCIES'
    scope_frozen_before_send: Literal[False] = False
    execution_allowed: Literal[False] = False
    reuse_authorized: Literal[False] = False
    semantic_certification: Literal[False] = False

    @model_validator(mode='after')
    def own_identity(self):
        if self.revision_id != 'candidate-revision-' + stable_sha256(self.request.model_dump(mode='json'))[:40]:
            raise ValueError('Revision identity differs from its explicit declaration')
        unit_ids = [u.origin.unit_id for u in self.units]
        if len(unit_ids) != len(set(unit_ids)) or any(
                u.origin.candidate_id != self.request.child.candidate_id for u in self.units):
            raise ValueError('Every child lineage unit needs its unique original receipt origin')
        return self

    @property
    def digest(self):
        return stable_sha256(self.model_dump(mode='json'))
