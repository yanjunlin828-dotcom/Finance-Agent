"""Explicit one-call offline author repair, not an execution authorization."""
from typing import Literal
from pydantic import Field, model_validator

from .context_repair import RepairLimits
from .research_v2 import V2Model, Identifier, Digest, PacketIdentity


class WriterParagraphDisposition(V2Model):
    source_path: str = Field(pattern=r'^/paragraphs/(0|[1-9][0-9]*)$')
    action: Literal['PRESERVE', 'REPLACE', 'REMOVE']
    allowed_item_keys: tuple[Identifier, ...] = ()
    replacement_paragraph_id: Identifier | None = None


class WriterParagraphAddition(V2Model):
    paragraph_id: Identifier
    allowed_item_keys: tuple[Identifier, ...] = Field(min_length=1)


class WriterRepairLimits(RepairLimits):
    maximum_new_calls: int = Field(strict=True, ge=1, le=1)


class WriterRepairRequest(V2Model):
    contract_revision: Literal['writer-repair-request-1'] = 'writer-repair-request-1'
    source_candidate_id: Identifier
    source_candidate_sha256: Digest
    target_identity: PacketIdentity
    target_handoff_sha256: Digest
    dispositions: tuple[WriterParagraphDisposition, ...] = Field(min_length=1)
    additions: tuple[WriterParagraphAddition, ...] = ()
    # Only annotation namespaces can be renamed. Underlying accepted record
    # versions, prose, companies/items and original source bytes never change.
    handle_rebindings: dict[Literal['statements', 'boundaries', 'numbers', 'quotes'], dict[Identifier, Identifier]] = {}
    limits: WriterRepairLimits
    reason: str = Field(min_length=2)

    @model_validator(mode='after')
    def explicit_scope(self):
        paths = [d.source_path for d in self.dispositions]
        ids = [a.paragraph_id for a in self.additions]
        if len(set(paths)) != len(paths) or len(set(ids)) != len(ids):
            raise ValueError('Author scope requires unique original paths and addition identities')
        for d in self.dispositions:
            if (d.action == 'PRESERVE' and d.allowed_item_keys
                    or d.action != 'PRESERVE' and not d.allowed_item_keys
                    or d.action != 'REPLACE' and d.replacement_paragraph_id is not None
                    or len(set(d.allowed_item_keys)) != len(d.allowed_item_keys)):
                raise ValueError('Editable/removed paragraphs require explicit unique question owners')
        if not any(d.action == 'PRESERVE' for d in self.dispositions) or not any(d.action != 'PRESERVE' for d in self.dispositions):
            raise ValueError('Local author repair needs retained and edited/removed paragraphs')
        if any(len(set(a.allowed_item_keys)) != len(a.allowed_item_keys) for a in self.additions):
            raise ValueError('Added paragraph owners must be unique')
        if self.target_identity.role != 'WRITER':
            raise ValueError('Author repair requires its actual WRITER target')
        return self


class WriterRepairDelta(V2Model):
    wire_contract: Literal['CONTEXT_WRITER_DELTA_1']
    scope_id: Identifier
    replacements: dict[str, dict]
    removed_paths: tuple[str, ...]
    additions: tuple[dict, ...]
