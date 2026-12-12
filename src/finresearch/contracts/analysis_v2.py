"""U3 analysis envelope: numerical anchors, disclosure attribution and sufficiency.

Semantic evaluations remain MODEL_SELF in explicit replay and opt-in LIVE;
the program checks identities, numbers and exact source quotes, not causality.
"""
from decimal import Decimal
from typing import Literal
from pydantic import Field
from .research_v2 import V2Model, AnalysisProposal, VersionRef, Identifier


class ContextLimits(V2Model):
    maximum_message_utf8_bytes: int = Field(gt=0)
    maximum_context_utf8_bytes: int = Field(gt=0)
    purpose: Literal["OFFLINE_ENGINEERING_ONLY", "FROZEN_RUNTIME"]


class NumericClaim(V2Model):
    phenomenon_ref: VersionRef
    calculation_ref: VersionRef
    comparison_period: tuple[int, int]
    value: Decimal | None
    output_unit: str
    status: str
    direction: Literal["INCREASE", "DECREASE", "UNCHANGED", "LEVEL", "NOT_COMPARABLE"]


class DisclosureClaim(V2Model):
    phenomenon_ref: VersionRef
    source_ref: VersionRef
    locator_index: int = Field(ge=0)
    quote: str = Field(min_length=2)
    attribution: Literal["COMPANY_DISCLOSURE"]


class RequirementEvaluation(V2Model):
    requirement_id: Identifier
    status: Literal["MET", "LIMITED", "OPEN"]
    basis_refs: tuple[VersionRef, ...] = ()
    explanation: str = Field(min_length=2)
    limitations: tuple[str, ...] = Field(min_length=1)
    evaluation_source: Literal["MODEL_SELF"] = "MODEL_SELF"


class NeedEvaluation(V2Model):
    need_id: Identifier
    status: Literal["SATISFIED", "LIMITED", "OPEN"]
    basis_refs: tuple[VersionRef, ...] = ()
    explanation: str = Field(min_length=2)
    limitations: tuple[str, ...] = Field(min_length=1)
    evaluation_source: Literal["MODEL_SELF"] = "MODEL_SELF"


class AnalysisResponse(V2Model):
    proposal: AnalysisProposal
    numeric_claims: tuple[NumericClaim, ...] = ()
    disclosure_claims: tuple[DisclosureClaim, ...] = ()
    requirement_evaluations: tuple[RequirementEvaluation, ...]
    need_evaluations: tuple[NeedEvaluation, ...] = ()


class ValidationReport(V2Model):
    accepted: bool
    errors: tuple[str, ...]
    semantic_certification: Literal[False] = False
    evaluation_source: Literal["MODEL_SELF"] = "MODEL_SELF"
