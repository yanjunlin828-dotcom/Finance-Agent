"""One explicit DeepSeek HTTP request; no retry, repair, or replay impersonation."""
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import json
import os
import time
from pathlib import Path
import urllib.error
import urllib.request

from finresearch.contracts.live_v2 import LiveModelConfig
from finresearch.contracts.metrics import stable_sha256
from finresearch.model.probe_guard import redact_sensitive
from finresearch.storage.research_store_v2 import encoded
from finresearch.workflow.orchestration.session_executor import atomic_artifact


class LiveTransportFailure(RuntimeError):
    """Outcome may have incurred cost; its audit is retained, no automatic resend."""


def read_with_deadline(response, deadline, audit, *, maximum_bytes=4000000):
    """Read bounded chunks with an absolute monotonic deadline.

    A provider can keep a connection alive with whitespace. Socket inactivity
    timeouts alone would then restart indefinitely. Preserve partial public
    bytes on failure; they are diagnostic, never a reliable model receipt.
    """
    chunks = []
    size = 0
    try:
        while True:
            remaining = deadline-time.monotonic()
            if remaining<=0:
                raise TimeoutError('absolute request deadline')
            socket = getattr(getattr(getattr(response,'fp',None),'raw',None),'_sock',None)
            if socket is not None:
                socket.settimeout(remaining)
            chunk = response.read1(min(65536,maximum_bytes-size+1))
            if time.monotonic()>deadline:
                raise TimeoutError('absolute request deadline')
            if not chunk:
                break
            chunks.append(chunk)
            size += len(chunk)
            if size>maximum_bytes:
                raise ValueError('supplier response byte envelope exceeded')
        raw = b''.join(chunks)
        audit['received_body_bytes'] = size
        audit['received_body_sha256'] = hashlib.sha256(raw).hexdigest()
        return raw
    except Exception:
        raw = b''.join(chunks)
        audit['partial_body_bytes'] = len(raw)
        audit['partial_body_sha256_before_redaction'] = hashlib.sha256(raw).hexdigest()
        audit['partial_body_utf8'] = raw.decode('utf-8',errors='replace')
        raise


def request_body(config, role, messages):
    body = {'model':config.model,'messages':list(messages),'response_format':{'type':'json_object'},
            'max_tokens':config.maximum_output_tokens[role],'thinking':{'type':config.thinking_mode}}
    if config.thinking_mode=='enabled':
        body['reasoning_effort'] = config.reasoning_effort
    else:
        body['temperature'] = 0
    return body


class LiveJsonTransport:
    def __init__(self, session, role, *, opener=None):
        if role not in {'PLANNER','ANALYSIS','WRITER'} or not session.runtime.live_enabled:
            raise ValueError('真实transport必须绑定LIVE任务及角色')
        self.session, self.role = session, role
        self.config = LiveModelConfig.model_validate(session.runtime.model_config_public)
        self.opener = opener or urllib.request.urlopen
        self.calls = 0

    def prepare(self, identity, messages):
        """Preflight exact messages and wire body before reservation/journaling."""
        if identity.role != self.role or stable_sha256(messages) != identity.prompt_sha256:
            raise ValueError('真实模型角色/实际消息身份不一致')
        key = os.environ.get(self.config.credential_environment_variable)
        if not key:
            raise ValueError('DEEPSEEK_API_KEY未配置')
        body = request_body(self.config,self.role,messages)
        wire = encoded(body).encode('utf-8')
        if len(wire) > self.config.maximum_wire_utf8_bytes:
            raise ValueError('真实请求含API包装超出字节上限；拒绝静默截断')
        coordinator = getattr(self.session, 'batch_calls', None)
        if coordinator is not None:
            from .role_envelope import role_bounds, request_measurement
            envelope = coordinator.batch.policy.role_envelopes.get(self.role)
            if envelope is None:
                raise ValueError('真实角色未授权')
            control = self.session.research_control
            bound = role_bounds(self.config, envelope, self.role,
                writer_reserved_cost=control.limits.writer_reserved_cost if control else None)
            report = request_measurement(self.config, self.role, messages, bound)
            if not report['fits']:
                raise ValueError('真实请求超过冻结角色包络：' + ','.join(report['errors']))
        # Byte count is a conservative token upper bound, not a tokenizer count.
        estimate = (Decimal(len(wire))*self.config.input_usd_per_million_tokens +
                    Decimal(body['max_tokens'])*self.config.output_usd_per_million_tokens) / Decimal(1000000)
        return wire, estimate

    def send(self, identity, wire):
        """Send once and save full public response/usage before returning raw text."""
        from finresearch.workflow.experiments.experiment_calls import require_batch_attachment
        require_batch_attachment(self.session, for_execution=True)
        self.session.batch_calls.claim_transport(identity, wire)
        key = os.environ.get(self.config.credential_environment_variable)
        if not key:
            raise ValueError('真实发送前凭据缺失')
        def safe(value):
            if isinstance(value,str):
                return value.replace(key,'[REDACTED]')
            if isinstance(value,dict):
                return {k:safe(v) for k,v in redact_sensitive(value).items()}
            if isinstance(value,list):
                return [safe(v) for v in value]
            return value
        directory = self.session.directory/'live_transport'
        request_sha = hashlib.sha256(wire).hexdigest()
        atomic_artifact(directory/(request_sha+'.request.json'),wire.decode('utf-8'))
        audit = {'provider':'deepseek','model':self.config.model,'role':self.role,'work_item_id':identity.work_item_id,
                 'request_body_sha256':request_sha,'wire_utf8_bytes':len(wire),'mode':'LIVE',
                 'started_at_utc':datetime.now(timezone.utc).isoformat(timespec='milliseconds'),
                 'pricing':self.config.model_dump(mode='json'),'usage':None,'estimated_cost_usd':None,'status':'UNKNOWN'}
        request = urllib.request.Request(self.config.base_url+'/chat/completions',data=wire,
            headers={'Authorization':'Bearer '+key,'Content-Type':'application/json'},method='POST')
        self.calls += 1
        deadline = time.monotonic()+self.config.single_call_timeout_seconds
        audit['timeout_semantics'] = 'ABSOLUTE_MONOTONIC_DEADLINE_WITH_REMAINING_SOCKET_TIMEOUT'
        try:
            with self.opener(request,timeout=self.config.single_call_timeout_seconds) as response:
                raw = read_with_deadline(response,deadline,audit).decode('utf-8')
                envelope = safe(json.loads(raw))
                audit['http_status'] = response.status
            audit['provider_response'] = envelope
            usage = envelope.get('usage') or {}
            audit['usage'] = usage
            incoming,outgoing = usage.get('prompt_tokens'),usage.get('completion_tokens')
            cost = None
            if isinstance(incoming,int) and not isinstance(incoming,bool) and incoming>=0 and isinstance(outgoing,int) and not isinstance(outgoing,bool) and outgoing>=0:
                cost = (Decimal(incoming)*self.config.input_usd_per_million_tokens + Decimal(outgoing)*self.config.output_usd_per_million_tokens)/Decimal(1000000)
                audit['estimated_cost_usd'] = str(cost)
            choice = envelope['choices'][0]
            audit['finish_reason'] = choice.get('finish_reason')
            text = choice['message']['content']
            if not isinstance(text,str):
                raise ValueError('供应商响应content不是文本')
            # Even length-limited/invalid JSON is retained as a reliable receipt;
            # downstream business validation decides, without another model call.
            audit['status'] = 'RECEIVED'
        except Exception as exc:
            audit['exception_type'] = type(exc).__name__
            if isinstance(exc,urllib.error.HTTPError):
                audit['http_status'] = exc.code
                try:
                    audit['error_body'] = safe(read_with_deadline(exc,deadline,audit).decode('utf-8',errors='replace'))
                except Exception:
                    pass  # Original HTTP status remains known; never wait anew.
            audit['finished_at_utc'] = datetime.now(timezone.utc).isoformat(timespec='milliseconds')
            atomic_artifact(directory/(identity.work_item_id+'.response.json'),encoded(safe(audit)))
            raise LiveTransportFailure(type(exc).__name__) from None
        audit['finished_at_utc'] = datetime.now(timezone.utc).isoformat(timespec='milliseconds')
        atomic_artifact(directory/(identity.work_item_id+'.response.json'),encoded(safe(audit)))
        return {'raw_text':safe(text)},safe(audit),cost


def assert_role_client(session, client, replay_type, role):
    if session.runtime.live_enabled:
        if type(client) is not LiveJsonTransport or client.session is not session or client.role != role:
            raise ValueError('LIVE任务只能使用明确绑定的真实角色transport')
    elif type(client) is not replay_type:
        raise ValueError('LIVE禁用；仅接受显式回放transport')


def invoke_role(session, work_id, client, messages, **hooks):
    if session.runtime.live_enabled:
        return session.call_live(work_id,client,messages,**hooks)
    return session.call_offline_fixture(work_id,lambda:{'raw_text':client.send(messages)},**hooks)


def model_identity(session, offline_identity):
    return ({'transport':'LIVE','runtime':session.runtime.model_dump(mode='json')} if session.runtime.live_enabled else offline_identity)
