"""Offline repair preparation, separate from the eventual sender contract."""
from decimal import Decimal
from typing import Literal
from pydantic import Field, model_validator
from .research_v2 import V2Model, Identifier, Digest

Section = Literal['source_facts', 'mutations', 'items', 'needs', 'need_evaluations', 'extra_relations']


class RepairDisposition(V2Model):
    unit_id: Identifier
    action: Literal['PRESERVE', 'REPLACE', 'REMOVE']


class RepairAddition(V2Model):
    section: Section
    maximum_count: int = Field(gt=0, strict=True)
    allowed_item_ids: tuple[Identifier, ...] = Field(min_length=1)


class RepairLimits(V2Model):
    mode: Literal['OFFLINE_ONLY']
    maximum_new_calls: int = Field(gt=0, strict=True)
    maximum_simulated_cost: Decimal = Field(gt=0, allow_inf_nan=False)
    maximum_valid_seconds: int = Field(gt=0, strict=True)
    maximum_delta_utf8_bytes: int = Field(gt=0, strict=True)
    maximum_output_tokens: int = Field(gt=0, strict=True)
    automatic_retry: Literal[False] = False


class RepairScopeRequest(V2Model):
    contract_revision: Literal['context_repair_scope_request_1'] = 'context_repair_scope_request_1'
    reuse_proof_id: Identifier
    dispositions: tuple[RepairDisposition, ...] = Field(min_length=1)
    additions: tuple[RepairAddition, ...]
    limits: RepairLimits
    reason: str = Field(min_length=2)

    @model_validator(mode='after')
    def one_explicit_disposition(self):
        ids = [d.unit_id for d in self.dispositions]
        if len(ids) != len(set(ids)):
            raise ValueError('Every original root has one explicit repair disposition')
        fields = [a.section for a in self.additions]
        if len(fields) != len(set(fields)) or any(len(set(a.allowed_item_ids)) != len(a.allowed_item_ids) for a in self.additions):
            raise ValueError('Addition bounds require unique sections and item owners')
        if not any(d.action == 'PRESERVE' for d in self.dispositions) or not any(d.action != 'PRESERVE' for d in self.dispositions):
            raise ValueError('A local repair needs both explicitly retained and editable roots')
        return self


class DeltaAddition(V2Model):
    section: Section
    key: str | None
    body: dict


class RepairDelta(V2Model):
    wire_contract: Literal['CONTEXT_ANALYSIS_DELTA_1']
    scope_id: Identifier
    replacements: dict[Identifier, dict]
    removed_unit_ids: tuple[Identifier, ...]
    additions: tuple[DeltaAddition, ...]
