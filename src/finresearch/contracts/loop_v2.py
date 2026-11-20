"""U4 explicit offline task envelope and version-bound research replies.

Amounts are fixture accounting, never approval for supplier calls. Runtime's
round/action limits remain authoritative; no implicit unlimited call/time cap.
"""
from decimal import Decimal
from typing import Literal
from pydantic import Field, model_validator
from .research_v2 import V2Model, Identifier, Digest, FinancialScope


class LoopLimits(V2Model):
    purpose: Literal["OFFLINE_ENGINEERING_ONLY"]
    maximum_total_model_calls: int = Field(ge=2, le=14)
    maximum_elapsed_seconds: int = Field(gt=0)
    simulated_currency_limit: Decimal = Field(gt=0)
    writer_reserved_cost: Decimal = Field(gt=0)
    estimated_cost_per_call: Decimal = Field(ge=0)
    simulated_actual_cost_per_call: Decimal = Field(ge=0)
    derivation: str = Field(min_length=10)

    @model_validator(mode="after")
    def finite_envelope(self):
        amounts = (self.simulated_currency_limit, self.writer_reserved_cost,
                   self.estimated_cost_per_call, self.simulated_actual_cost_per_call)
        if not all(v.is_finite() for v in amounts):
            raise ValueError("模拟费用必须有限")
        if self.writer_reserved_cost > self.simulated_currency_limit:
            raise ValueError("作者预留超过全任务模拟额度")
        return self


class ResearchReply(V2Model):
    reply_id: Identifier
    expected_state_sha256: Digest
    expected_revision: int = Field(ge=0)
    scope: FinancialScope
    answers: tuple[str, ...] = Field(min_length=1)
    disposition: Literal["CONTINUE_REGISTERED_READS", "STOP_LIMITED"]

