"""Program-side structural readiness, never model or semantic approval."""
from typing import Annotated, Literal

from pydantic import Field, StrictBool, StrictInt, model_validator

from .research_v2 import V2Model, Digest
from .metrics import stable_sha256


class WriterReadinessReport(V2Model):
    contract_revision: Literal['context_writer_readiness_1'] = 'context_writer_readiness_1'
    input_revision: Annotated[StrictInt, Field(ge=0)]
    spec_sha256: Digest
    source_lock_sha256: Digest
    frozen_protocol_sha256: Digest
    candidate_stop_sha256: Digest
    accepted_commits_sha256: Digest
    accepted: StrictBool
    blockers: tuple[str, ...]
    preflight: dict
    authority: Literal['STRUCTURAL_PREWRITER_NOT_SEMANTIC_CERTIFICATION'] = 'STRUCTURAL_PREWRITER_NOT_SEMANTIC_CERTIFICATION'
    semantic_certification: Literal[False] = False

    @model_validator(mode='after')
    def consistent_decision(self):
        if self.accepted != (not self.blockers) or self.preflight.get('accepted') is not self.accepted:
            raise ValueError('Readiness must retain its actual preflight decision and blockers')
        if len(set(self.blockers)) != len(self.blockers) or any(not b.strip() for b in self.blockers):
            raise ValueError('Readiness blockers must be explicit and unique')
        return self

    @property
    def digest(self):
        return stable_sha256(self.model_dump(mode='json'))
