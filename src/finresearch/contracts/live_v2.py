"""Explicit opt-in LIVE contracts; offline policies retain their original meaning."""
from decimal import Decimal
from typing import Literal
from pydantic import Field, model_validator
from .research_v2 import RuntimePolicy, V2Model, PacketIdentity, BudgetReservation, JsonValue


class LiveModelConfig(V2Model):
    provider: Literal['deepseek'] = 'deepseek'
    model: Literal['deepseek-flash','deepseek-v4-pro']
    base_url: Literal['https://api.deepseek.com'] = 'https://api.deepseek.com'
    credential_environment_variable: Literal['DEEPSEEK_API_KEY'] = 'DEEPSEEK_API_KEY'
    execution_mode: Literal['LIVE'] = 'LIVE'
    currency_policy: Literal['TRACK_ONLY_USER_AUTHORIZED']
    approved_external_data_scope: Literal['PUBLIC_LOCKED_ANNUAL_REPORTS_AND_RESEARCH_QUESTION']
    authorization: str = Field(min_length=10)
    single_call_timeout_seconds: int = Field(gt=0, le=600)
    maximum_wire_utf8_bytes: int = Field(gt=0, le=850000)
    thinking_mode: Literal['enabled','disabled']
    reasoning_effort: Literal['low','high']
    maximum_output_tokens: dict[Literal['PLANNER','ANALYSIS','WRITER'], int]
    input_usd_per_million_tokens: Decimal = Field(ge=0)
    output_usd_per_million_tokens: Decimal = Field(ge=0)
    pricing_source: Literal['https://api-docs.deepseek.com/quick_start/pricing/']
    pricing_checked_at: str
    cost_method: Literal['CONSERVATIVE_PEAK_ALL_INPUT_CACHE_MISS_NOT_BILL']

    @model_validator(mode='after')
    def envelope(self):
        if set(self.maximum_output_tokens) != {'PLANNER','ANALYSIS','WRITER'}:
            raise ValueError('三个角色必须分别配置输出上限')
        if any(isinstance(v,bool) or v<=0 or v>65536 for v in self.maximum_output_tokens.values()):
            raise ValueError('输出token上限无效')
        if not self.input_usd_per_million_tokens.is_finite() or not self.output_usd_per_million_tokens.is_finite():
            raise ValueError('价格估算必须为有限数')
        return self

    @property
    def maximum_call_cost(self):
        return (Decimal(self.maximum_wire_utf8_bytes) * self.input_usd_per_million_tokens
                + Decimal(max(self.maximum_output_tokens.values())) * self.output_usd_per_million_tokens) / Decimal(1000000)


class LiveRuntimePolicy(RuntimePolicy):
    live_enabled: Literal[True] = True
    execution_mode: Literal['LIVE'] = 'LIVE'
    maximum_message_utf8_bytes: int = Field(gt=0)
    maximum_context_utf8_bytes: int = Field(gt=0)
    model_config_public: LiveModelConfig


class LiveLoopLimits(V2Model):
    purpose: Literal['LIVE_USER_AUTHORIZED'] = 'LIVE_USER_AUTHORIZED'
    maximum_total_model_calls: int = Field(ge=2, le=14)
    maximum_elapsed_seconds: int = Field(gt=0)
    writer_reserved_cost: Decimal = Field(gt=0)
    estimated_cost_per_call: Decimal = Field(gt=0)
    currency_policy: Literal['TRACK_ONLY_USER_AUTHORIZED'] = 'TRACK_ONLY_USER_AUTHORIZED'
    derivation: str = Field(min_length=10)

    @model_validator(mode='after')
    def finite_estimates(self):
        if not self.writer_reserved_cost.is_finite() or not self.estimated_cost_per_call.is_finite():
            raise ValueError('预留估算必须有限')
        return self


class LiveCallReceiptV2(V2Model):
    identity: PacketIdentity
    response: JsonValue
    reservation: BudgetReservation
    actual_cost: Decimal | None = Field(default=None, ge=0)
    mode: Literal['LIVE'] = 'LIVE'
    transport_audit: dict[str, JsonValue]
