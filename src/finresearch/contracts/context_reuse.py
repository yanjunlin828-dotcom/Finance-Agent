"""Explicit unchanged-content transfer proposal; never repair authorization."""
from typing import Literal
from pydantic import Field, model_validator
from .research_v2 import V2Model, Identifier, Digest, PacketIdentity
from .context_revisions import RevisionCandidate

Namespace = Literal['references', 'calculations', 'sources', 'source_groups', 'shared_facts']


class CandidateReuseRequest(V2Model):
    contract_revision: Literal['context_candidate_reuse_request_1'] = 'context_candidate_reuse_request_1'
    source: RevisionCandidate
    target_identity: PacketIdentity
    target_context_sha256: Digest
    target_run_sha256: Digest
    unit_ids: tuple[Identifier, ...] = Field(min_length=1)
    choice_rebindings: dict[Namespace, dict[str, str]]
    reason: str = Field(min_length=2)

    @model_validator(mode='after')
    def explicit_scope(self):
        if len(set(self.unit_ids)) != len(self.unit_ids):
            raise ValueError('Reuse scope requires unique explicit source units')
        if self.target_identity.role != 'ANALYSIS' or self.target_run_sha256 == self.source.run_sha256:
            raise ValueError('Cross-run reuse requires a distinct original analysis target')
        if (self.source.binding.identity.company_id != self.target_identity.company_id
                or self.source.binding.identity.spec_sha256 != self.target_identity.spec_sha256):
            raise ValueError('Reuse cannot change company or frozen research specification')
        return self
