"""C1 frozen experiment/budget contracts. No amounts or LIVE grants defaulted."""
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, model_validator

from .context_quality_v2 import BatchPolicy, ProjectionIdentity
from .research_v2 import V2Model, Digest, Identifier

FailureCategory = Literal['PREFLIGHT_REJECTED', 'NETWORK_HTTP', 'JSON_SCHEMA', 'PLANNING_CONTRACT', 'CANCELLED',
    'ANALYSIS_CONTRACT', 'ADOPTION_COVERAGE', 'AUTHOR_HANDOFF', 'AUTHOR_BINDING',
    'CONTENT_SEMANTIC', 'OUTPUT_LENGTH', 'EMPTY_OUTPUT', 'UNKNOWN_EFFECT']


class RoleEnvelope(V2Model):
    maximum_wire_utf8_bytes: int = Field(gt=0, strict=True)
    maximum_output_tokens: int = Field(gt=0, strict=True)
    maximum_call_reserve: Decimal = Field(gt=0, allow_inf_nan=False)


class BatchAuthorization(BatchPolicy):
    schema_version: Literal[2] = 2
    ledger_root: str = Field(min_length=1)
    scope_sha256: Digest
    allowed_model_config_sha256: tuple[Digest, ...] = Field(min_length=1)
    role_envelopes: dict[Literal['PLANNER', 'ANALYSIS', 'WRITER'], RoleEnvelope]
    maximum_full_tasks: int = Field(gt=0, strict=True)
    maximum_stage_experiments: int = Field(gt=0, strict=True)
    failure_limits: dict[FailureCategory, Annotated[int, Field(gt=0, strict=True)]]
    authorization_subject: str = Field(min_length=2)

    @model_validator(mode='after')
    def frozen_limits(self):
        if not Path(self.ledger_root).is_absolute():
            raise ValueError('Batch ledger root must be explicitly absolute')
        if (self.currency_limit is None or not self.currency_limit.is_finite()
                or self.maximum_calls is None or self.maximum_consecutive_failures is None):
            raise ValueError('Batch requires explicit finite amount/call/failure limits')
        if not self.role_envelopes or any(isinstance(v, bool) or v <= 0 for v in self.failure_limits.values()):
            raise ValueError('Roles and positive failure limits must be frozen')
        if len(set(self.allowed_model_config_sha256)) != len(self.allowed_model_config_sha256):
            raise ValueError('Duplicate allowed model identity')
        return self


class StageExperimentIdentity(V2Model):
    schema_version: Literal[1] = 1
    contract_revision: Literal['unified_quality_2'] = 'unified_quality_2'
    experiment_id: Identifier
    batch_id: Identifier
    batch_policy_sha256: Digest
    parent_task_id: Identifier
    parent_manifest_sha256: Digest
    parent_contract_revision: Literal['unified_quality_1']
    role: Literal['ANALYSIS', 'WRITER']
    input_revision: int = Field(ge=0, strict=True)
    source_lock_sha256: Digest
    accepted_findings_sha256: Digest
    frozen_artifact_sha256: Digest
    projection_identity: ProjectionIdentity
    code_sha256: Digest
    model_config_sha256: Digest
    execution_enabled: Literal[False] = False
    semantic_certification: Literal[False] = False

    @model_validator(mode='after')
    def role_revision(self):
        if self.role != self.projection_identity.role or self.input_revision != self.projection_identity.input_revision:
            raise ValueError('Stage role/revision does not match projection')
        return self


class BatchMemberBudget(V2Model):
    """Explicit per-member ceiling inside the original shared batch ledger."""
    contract_revision: Literal['batch_member_budget_1'] = 'batch_member_budget_1'
    member_id: Identifier
    member_kind: Literal['FULL_TASK', 'STAGE_EXPERIMENT']
    batch_policy_sha256: Digest
    member_identity_sha256: Digest
    currency_limit: Decimal = Field(gt=0, allow_inf_nan=False)
    maximum_calls: int = Field(gt=0, strict=True)
    authorization_reference: str = Field(min_length=10)


class SharedSupplierAuthorization(V2Model):
    """A new run's explicit binding; old authorization prose is not a grant."""
    contract_revision: Literal['shared_supplier_authorization_1'] = 'shared_supplier_authorization_1'
    execution_mode: Literal['OFFLINE_SUPPLIER_FIXTURE', 'P8_LIVE_EXPLICIT']
    pipeline_sha256: Digest
    task_identity_sha256: Digest
    profile_sha256: Digest
    model_config_sha256: Digest
    batch_policy_sha256: Digest
    maximum_usd: Decimal = Field(gt=0, allow_inf_nan=False)
    maximum_calls: int = Field(ge=2, strict=True)
    authorization_reference: str = Field(min_length=10)
    p8_admission_sha256: Digest | None = None

    @model_validator(mode='after')
    def explicit_mode(self):
        if len(self.authorization_reference.strip()) < 10:
            raise ValueError('A nonempty new authorization reference is required')
        if (self.execution_mode == 'P8_LIVE_EXPLICIT') != (self.p8_admission_sha256 is not None):
            raise ValueError('Only explicit P8 LIVE bindings require a verified admission artifact')
        return self
