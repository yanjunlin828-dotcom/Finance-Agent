"""Contracts for an optional external response producer; no research authority."""
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import uuid
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator
from finresearch.storage.local_paths import io_path

VERSION = 'FINRESEARCH_CHATGPT_SUBSCRIPTION_1'
DIRECTORY = io_path(__file__).parent
ROOT = DIRECTORY.parents[1]
RESOURCE = 'https://api.openai.com/v1'


class IntegrationError(ValueError):
    """A stable, credential-free error code for the caller."""


def encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


def digest(value):
    return hashlib.sha256(encoded(value).encode('utf8')).hexdigest()


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def read_json(path):
    return json.loads(io_path(path).read_text('utf8'))


def write_json(path, value, *, immutable=False):
    path = io_path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if immutable and path.exists():
        if read_json(path) != value:
            raise IntegrationError('IMMUTABLE_ARTIFACT_CONFLICT')
        return
    temporary = path.with_name(path.name + '.' + uuid.uuid4().hex + '.tmp')
    try:
        with temporary.open('x', encoding='utf8', newline='\n') as stream:
            stream.write(encoded(value) + '\n')
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary.exists():
            temporary.unlink()


def _code_inventory():
    paths = list(DIRECTORY.glob('*.py')) + list(DIRECTORY.glob('*.ps1'))
    return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(paths)}


IMPORTED_ADAPTER_CODE = _code_inventory()


def adapter_inventory():
    if _code_inventory() != IMPORTED_ADAPTER_CODE:
        raise IntegrationError('ADAPTER_CHANGED_SINCE_IMPORT_RESTART_REQUIRED')
    return dict(IMPORTED_ADAPTER_CODE)


class StrictModel(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True, frozen=True)


class SubscriptionConfig(StrictModel):
    version: Literal['FINRESEARCH_CHATGPT_SUBSCRIPTION_1'] = VERSION
    provider: Literal['chatgpt_subscription'] = 'chatgpt_subscription'
    base_url: Literal['https://api.openai.com/v1'] = RESOURCE
    model: Literal['gpt-6.1-terra', 'gpt-6.1-sol', 'gpt-6.2-sol'] = 'gpt-6.1-terra'
    reasoning_effort: Literal['none', 'low', 'medium', 'high', 'xhigh', 'max'] = 'none'
    service_tier: Literal['priority'] | None = Field(default=None, exclude_if=lambda v: v is None)
    single_call_timeout_seconds: int = Field(gt=0, le=600)
    maximum_wire_utf8_bytes: int = Field(gt=0, le=850000)
    maximum_stream_utf8_bytes: int = Field(default=128000000, gt=0, le=128000000)
    maximum_event_utf8_bytes: int = Field(default=4000000, gt=0, le=4000000)
    maximum_stream_events: int = Field(default=300000, gt=0, le=300000)
    credential_storage: Literal['WINDOWS_CURRENT_USER_DPAPI'] = 'WINDOWS_CURRENT_USER_DPAPI'
    server_output_token_limit: Literal['UNAVAILABLE_ON_SUBSCRIPTION_ROUTE'] = 'UNAVAILABLE_ON_SUBSCRIPTION_ROUTE'

    @model_validator(mode='after')
    def model_reasoning_compatibility(self):
        if self.model == 'gpt-6.1-sol' and self.reasoning_effort == 'none':
            raise ValueError('GPT_6_1_SOL_REQUIRES_SUPPORTED_REASONING_EFFORT')
        if self.model == 'gpt-6.2-sol' and self.reasoning_effort == 'none':
            raise ValueError('GPT_6_2_SOL_REQUIRES_SUPPORTED_REASONING_EFFORT')
        return self


class SubscriptionPolicy(StrictModel):
    execution_mode: Literal['SUBSCRIPTION_FIXTURE', 'CHATGPT_SUBSCRIPTION_LIVE']
    purpose: Literal['RESEARCH', 'PROBE', 'PLANNING_EVALUATION'] = 'RESEARCH'
    authorization_reference: str = Field(min_length=10)
    account_registration_sha256: str = Field(pattern=r'^[a-f0-9]{64}$')
    scope_sha256: str = Field(pattern=r'^[a-f0-9]{64}$')
    maximum_calls: int = Field(ge=1, le=14)
    maximum_elapsed_seconds: int = Field(gt=0)
    maximum_response_utf8_bytes: int = Field(gt=0)
    credits_permission: Literal['USER_MANAGED_UNKNOWN', 'USER_CONFIRMED_PLAN_ONLY']
    automatic_generation_retry: Literal[False] = False

    @model_validator(mode='after')
    def research_writer(self):
        if self.purpose == 'RESEARCH' and self.maximum_calls < 2:
            raise ValueError('RESEARCH_REQUIRES_WRITER_OPPORTUNITY')
        if self.purpose == 'PLANNING_EVALUATION' and self.maximum_calls != 1:
            raise ValueError('PLANNING_EVALUATION_REQUIRES_ONE_CALL')
        return self


def registration_fingerprint(account):
    return digest({k: account[k] for k in ('issuer', 'subject', 'client_id', 'ext_agent_host_id')})
