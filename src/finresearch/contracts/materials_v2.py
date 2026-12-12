"""U2 contracts: user slot filling and verified materials, never AI judgments."""
from __future__ import annotations

from typing import Literal
from pydantic import Field, model_validator
from .research_v2 import (V2Model, Identifier, Digest, FinancialScope, TaskSpecV2,
    MaterialNeed, PlanProposal, MaterialAction, MaterialResult, MaterialDelta, CoverageItem,
    RecordVersion, RecordPayload, Identifier)


class RawMaterialRecord(V2Model):
    record_id: Identifier
    payload: RecordPayload


class RawMaterialGroup(V2Model):
    """Typed read receipt, not yet source-accepted or registered."""
    status: Literal["FOUND", "NO_HIT", "UNAVAILABLE", "AMBIGUOUS", "TRANSIENT_FAILURE", "NEEDS_INPUT", "REQUIRES_NEW_SNAPSHOT"]
    records: tuple[RawMaterialRecord, ...]
    failure_type: str | None
    read_bytes: int = Field(ge=0, strict=True)

    @model_validator(mode="after")
    def envelope(self):
        ids = [r.record_id for r in self.records]
        if len(ids) != len(set(ids)):
            raise ValueError("工具结果组记录ID重复")
        if self.status in {"NO_HIT", "TRANSIENT_FAILURE", "NEEDS_INPUT", "REQUIRES_NEW_SNAPSHOT"} and self.records:
            raise ValueError("未取得/故障回执不得携带待登记资料")
        return self

    @property
    def actual_read_bytes(self) -> int:
        return sum(len(loc.text.encode("utf-8")) for r in self.records
            if r.payload.kind == "EVIDENCE" for loc in r.payload.locators)


class PlanningReply(V2Model):
    reply_id: Identifier
    request_id: Identifier
    expected_goal_version: int = Field(gt=0)
    expected_state_sha256: Digest
    scope: FinancialScope | None = None
    answers: tuple[str, ...] = ()
    confirm_proposal_sha256: Digest | None = None


class MaterialLimits(V2Model):
    schema_version: Literal[2] = 2
    maximum_initial_actions: Literal[51] = 51
    maximum_initial_text_queries_per_company: Literal[3] = 3
    maximum_pages_per_expansion: Literal[2] = 2
    derivation: str
    limit_type: Literal["ENGINEERING_ENVELOPE_NOT_FINANCIAL_THRESHOLD"]


class AcceptedPlan(V2Model):
    spec: TaskSpecV2
    needs: tuple[MaterialNeed, ...] = Field(min_length=1, max_length=51)
    proposal_sha256: Digest
    planner_work_item_id: Identifier

    @property
    def goal_sha256(self):
        from .metrics import stable_sha256
        return stable_sha256({"request": self.spec.request.model_dump(mode="json"),
            "goal": self.spec.confirmed_goal, "goal_version": self.spec.goal_version,
            "scope": self.spec.scope.model_dump(mode="json"),
            "requirements": [r.model_dump(mode="json") for r in self.spec.answer_requirements]})

    @model_validator(mode="after")
    def closed_needs(self):
        ids = [n.local_id for n in self.needs]
        allowed = {r.requirement_id for r in self.spec.answer_requirements}
        if len(set(ids)) != len(ids):
            raise ValueError("需求ID重复")
        for need in self.needs:
            if need.company_id not in self.spec.scope.companies or not need.answer_requirement_ids or not set(need.answer_requirement_ids) <= allowed:
                raise ValueError("资料需求公司/回答要求不属于冻结目标")
            if need.target_refs or need.locator_ref or need.kind in {"EXTEND_EXCERPT", "HUMAN_REVIEW", "CLARIFICATION"}:
                raise ValueError("首轮计划只接受首轮已登记读能力")
        return self


class PlanningState(V2Model):
    phase: Literal["PRE_INPUT", "READY", "POST_INPUT", "INVALID", "ACCEPTED", "REJECTED", "REPLAN_REQUIRED"]
    goal_version: int = Field(gt=0)
    resolved_scope: FinancialScope | None = None
    questions: tuple[str, ...] = ()
    answers: tuple[str, ...] = ()
    proposal: PlanProposal | None = None
    accepted: AcceptedPlan | None = None
    reason: str | None = None

    @model_validator(mode="after")
    def phase_contract(self):
        if (self.accepted is not None) != (self.phase == "ACCEPTED"):
            raise ValueError("接受状态与冻结计划不一致")
        if self.phase == "READY" and self.resolved_scope is None:
            raise ValueError("调用规划前必须填齐范围")
        if self.phase == "POST_INPUT" and (self.proposal is None or not self.questions):
            raise ValueError("规划后澄清必须保存原提案及问题")
        if self.accepted is not None and (self.accepted.spec.goal_version != self.goal_version or self.accepted.spec.scope != self.resolved_scope):
            raise ValueError("接受状态身份与冻结计划冲突")
        return self

    @property
    def digest(self):
        from .metrics import stable_sha256
        return stable_sha256(self.model_dump(mode="json"))


class MaterialBundle(V2Model):
    spec_sha256: Digest
    requested_needs: tuple[MaterialNeed, ...]
    revision_before: int = Field(ge=0)
    revision_after: int = Field(ge=0)
    actions: tuple[MaterialAction, ...]
    results: tuple[MaterialResult, ...]
    records: tuple[RecordVersion, ...]
    coverage: tuple[CoverageItem, ...]
    delta: MaterialDelta
    missing_need_ids: tuple[Identifier, ...]
    initial_actions_used: int = Field(ge=0)
    incremental_actions_used: int = Field(ge=0)
    read_attempts: int = Field(ge=0)
    read_utf8_bytes: int = Field(ge=0)
    source_acceptance_sha256: Digest

    @model_validator(mode="after")
    def scoped_coverage(self):
        keys = [(c.company_id, c.requirement_id) for c in self.coverage]
        if any(c is None for c, _ in keys) or len(set(keys)) != len(keys):
            raise ValueError("资料覆盖必须按公司及回答要求唯一登记")
        return self
