"""Explicit supplier for the message-exchange API, never a replay transport.

The engine receipts remain response-processing receipts. Provider receipts and
one C1 LIVE budget for research AND writer separately describe paid execution.
No native q2/C6-stage LIVE gate or historical receipt is changed by this bridge.
"""
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import json
import os
import time
import urllib.error
import urllib.request

from finresearch.contracts.experiment import BatchAuthorization
from finresearch.contracts.live_v2 import LiveModelConfig
from finresearch.contracts.metrics import stable_sha256
from finresearch.model.experiment_budget import ExperimentBudget, BatchLimit
from finresearch.model.live_v2 import request_body, read_with_deadline
from finresearch.storage.local_paths import io_path
from finresearch.storage.research_store_v2 import encoded, CommitConflict
from finresearch.workflow.orchestration.research_router import ResearchStop
from finresearch.storage.session_store import task_lock, UnsafeResume, Cancelled
from .pipeline import ResearchPipeline, _immutable, _read, _check_implementation

BRIDGE = 'CONTEXT_PIPELINE_DEEPSEEK_PROVIDER_1'
PROFILE = 'configs/providers/deepseek_flash_1017.json'
TERMINAL = {'INVALID', 'REJECTED', 'REPLAN_REQUIRED', 'CANCELLED', 'RESOURCE_STOPPED',
            'MODEL_OUTPUT_INVALID', 'CONTEXT_INSUFFICIENT', 'REQUIRES_NEW_SNAPSHOT'}


def credential(env_file=None):
    """Read the existing named key only; never execute shell/dotenv expressions."""
    key = os.environ.get('DEEPSEEK_API_KEY', '').strip()
    if not key and env_file is not None:
        for line in io_path(env_file).read_text(encoding='utf-8-sig').splitlines():
            name, sep, value = line.strip().removeprefix('export ').partition('=')
            if sep and name.strip() == 'DEEPSEEK_API_KEY':
                value = value.strip()
                if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                    value = value[1:-1]
                key = value.strip()
                break
    if not key:
        raise ValueError('DEEPSEEK_API_KEY_NOT_FOUND: set the current-process variable or pass --env-file')
    if any(c in key for c in '\r\n\x00'):
        raise ValueError('Invalid credential encoding')
    return key


def _no_redirect(request, fp, code, msg, headers, newurl):
    raise ValueError('Supplier redirect refused')


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    redirect_request = staticmethod(_no_redirect)


def _opener():
    return urllib.request.build_opener(_NoRedirect()).open


def check_connection(*, env_file=None, opener=None):
    """Authenticated GET /models only. No generation or billable research."""
    key = credential(env_file)
    request = urllib.request.Request('https://api.deepseek.com/models',
        headers={'Authorization': 'Bearer ' + key, 'Accept': 'application/json'})
    try:
        with (opener or _opener())(request, timeout=30) as response:
            raw = read_with_deadline(response, time.monotonic() + 30, {}, maximum_bytes=200000)
            rows = json.loads(raw)['data']
        selected = [dict((k, row[k]) for k in ('id', 'name', 'context_window', 'max_output_tokens') if k in row)
                    for row in rows if row.get('id') == 'deepseek-flash']
        if not selected:
            raise ValueError('Requested model not present in authenticated model list')
        return {'status': 'CONNECTED', 'model': selected[0], 'generation_calls': 0,
                'version_source': 'https://api-docs.deepseek.com/quick_start/pricing/',
                'expected_checkpoint': 'DeepSeek-V4.1-Flash-1017',
                'version_semantics': 'OFFICIAL_ROLLING_ALIAS_NOT_IMMUTABLE_CHECKPOINT_PIN'}
    except Exception as exc:
        status = exc.code if isinstance(exc, urllib.error.HTTPError) else None
        raise ValueError('DeepSeek connection failed: ' + type(exc).__name__ + (':' + str(status) if status else '')) from None


def usage_cost(usage, config):
    """Peak/all-miss reserve reconciliation; unknown usage keeps the reserve.

    Prompt cache hits and off-peak discounts are separately reported, never
    counted twice or assumed. completion_tokens already includes reasoning.
    """
    incoming, outgoing = usage.get('prompt_tokens'), usage.get('completion_tokens')
    if any(type(v) is not int or v < 0 for v in (incoming, outgoing)):
        return None
    return (Decimal(incoming) * config.input_usd_per_million_tokens +
            Decimal(outgoing) * config.output_usd_per_million_tokens) / Decimal(1000000)


def _redact(value, key):
    if isinstance(value, str):
        return value.replace(key, '[REDACTED]') if key is not None else value
    if isinstance(value, list):
        return [_redact(v, key) for v in value]
    if isinstance(value, dict):
        return {k: '[REDACTED]' if k.lower() in {'authorization', 'api_key', 'secret', 'access_token'}
                else _redact(v, key) for k, v in value.items()}
    return value


class DeepSeekProvider:
    """One immutable per-run supplier binding, finite LIVE budget, no resend."""
    @classmethod
    def create(cls, pipeline, config, *, maximum_usd, maximum_calls, authorization):
        pipeline._check_profile()
        if pipeline.profile.reviewed:
            raise ValueError('Reviewed candidate supplier production is closed until its P8 authorization gate')
        _check_implementation(pipeline.root)
        config = LiveModelConfig.model_validate(config)
        if config.model != 'deepseek-flash' or config.pricing_checked_at != '2026-10-24':
            raise ValueError('This provider profile must explicitly select the reviewed Flash alias/prices')
        if (type(maximum_calls) is not int or not 2 <= maximum_calls <= pipeline.limits.maximum_total_model_calls
                or len(authorization.strip()) < 10):
            raise ValueError('Explicit task call cap and authorization statement required')
        amount = Decimal(maximum_usd)
        if not amount.is_finite() or amount <= 0:
            raise ValueError('Explicit finite positive USD cap required')
        directory = pipeline.directory / 'provider'
        if directory.exists() or pipeline.batch.snapshot()['calls']:
            raise ValueError('Provider binding requires a fresh, uncalled task; no retrofit/reset')
        data = {'bridge': BRIDGE, 'pipeline_sha256': stable_sha256(pipeline.config),
                'config': config.model_dump(mode='json'), 'maximum_usd': str(amount),
                'maximum_calls': maximum_calls, 'authorization': authorization}
        directory.mkdir()
        _immutable(directory / 'binding.json', data)
        _immutable(directory / 'identity.json', {'sha256': stable_sha256(data)})
        self = cls._bind(pipeline, data, initialize=True)
        _immutable(directory / 'ready.json', {'sha256': stable_sha256(data)})
        return self

    @classmethod
    def open(cls, pipeline):
        pipeline._check_profile()
        if pipeline.profile.reviewed:
            raise UnsafeResume('Reviewed candidate cannot reuse a legacy supplier binding')
        directory = pipeline.directory / 'provider'
        data = _read(directory / 'binding.json')
        expected = {'sha256': stable_sha256(data)}
        if (_read(directory / 'identity.json') != expected or _read(directory / 'ready.json') != expected
                or data['bridge'] != BRIDGE or data['pipeline_sha256'] != stable_sha256(pipeline.config)):
            raise UnsafeResume('Provider binding or original pipeline changed')
        return cls._bind(pipeline, data, initialize=False)

    @classmethod
    def _bind(cls, pipeline, data, *, initialize):
        self = cls()
        self.pipeline, self.binding = pipeline, data
        self.directory = pipeline.directory / 'provider'
        self.config = LiveModelConfig.model_validate(data['config'])
        self.task_id = pipeline.session.store.task()['manifest']['task_id']
        config_sha = stable_sha256(data['config'])
        # Same conservative byte/output caps as the inherited supplier profile.
        reserve = self.config.maximum_call_cost
        policy = BatchAuthorization(batch_id='deepseek-' + stable_sha256(data)[:24], mode='LIVE',
            ledger_root=str(self.directory / 'budget'), scope_sha256=stable_sha256(pipeline.config['request']['explicit_scope']),
            currency_limit=data['maximum_usd'], maximum_calls=data['maximum_calls'], maximum_consecutive_failures=1,
            allowed_model_config_sha256=(config_sha,), role_envelopes={r: {
                'maximum_wire_utf8_bytes': self.config.maximum_wire_utf8_bytes,
                'maximum_output_tokens': self.config.maximum_output_tokens[r], 'maximum_call_reserve': reserve}
                for r in ('PLANNER', 'ANALYSIS', 'WRITER')}, maximum_full_tasks=1,
            maximum_stage_experiments=1, failure_limits={}, authorization_subject=data['authorization'],
            authorization_reference=data['authorization'])
        path = ExperimentBudget.canonical_path(policy)
        if not initialize and (not path.is_file() or not path.with_suffix('.policy.json').is_file()):
            raise UnsafeResume('Original LIVE provider budget missing; never reset paid/unknown calls')
        self.batch = ExperimentBudget.open(policy)
        if initialize:
            with self.batch.transaction() as conn:
                conn.execute('CREATE TABLE provider_artifact (kind TEXT, id TEXT, payload TEXT NOT NULL, digest TEXT NOT NULL, PRIMARY KEY(kind,id))')
            self.batch.register_member(self.task_id, 'FULL_TASK', data)
            self.batch.ensure_writer_hold(self.task_id, {'provider_binding': stable_sha256(data), 'role': 'WRITER'}, reserve)
        else:
            with self.batch.transaction() as conn:
                if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='provider_artifact'").fetchone():
                    raise UnsafeResume('Original provider receipt ledger missing')
        return self

    def _artifact(self, kind, call_id, data=None):
        with self.batch.transaction() as conn:
            self.batch._check(conn)
            row = conn.execute('SELECT payload,digest FROM provider_artifact WHERE kind=? AND id=?', (kind, call_id)).fetchone()
            if data is not None:
                payload, digest = encoded(data), stable_sha256(data)
                if row is not None and (row['payload'] != payload or row['digest'] != digest):
                    raise CommitConflict('Provider artifact cannot be replaced')
                if row is None:
                    conn.execute('INSERT INTO provider_artifact VALUES(?,?,?,?)', (kind, call_id, payload, digest))
                    row = {'payload': payload, 'digest': digest}
            if row is None:
                return None
            value = json.loads(row['payload'])
            if stable_sha256(value) != row['digest']:
                raise UnsafeResume('Provider artifact digest mismatch')
        _immutable(self.directory / kind / (call_id + '.json'), value)
        return value

    def status(self):
        return {'provider_execution': BRIDGE, 'supplier_mode': 'LIVE', 'model': self.config.model,
                'expected_checkpoint': 'DeepSeek-V4.1-Flash-1017', 'budget': self.batch.snapshot(),
                'engine_accounting': 'OFFLINE_RESPONSE_PROCESSING_ONLY_NOT_SUPPLIER_BILL',
                'engine': self.pipeline.status(), 'semantic_certification': False}

    def cancel(self):
        # Preserve prompt/receipt and possibly-sent reservations. Only the
        # future, unclaimed writer opportunity may be released.
        result = self.pipeline.cancel()
        self.batch.close_writer_hold(self.task_id, 'USER_CANCELLED')
        return self.status()

    def _apply(self, call_id, intent, receipt):
        if (receipt['identity'] != intent['identity'] or receipt['request_sha256'] != intent['request_sha256']
                or receipt['binding_sha256'] != stable_sha256(self.binding)):
            raise UnsafeResume('Supplier receipt identity mismatch')
        self.batch.settle(call_id, receipt['peak_all_miss_estimate_usd'], outcome='SUCCESS')
        try:
            response = self.pipeline.directory / 'responses' / (intent['request_id'] + '.json')
            if response.exists():
                if _read(response)['raw_text'] != receipt['raw_text']:
                    raise CommitConflict('Supplier receipt differs from frozen engine response')
            else:
                self.pipeline.submit(intent['request_id'], receipt['raw_text'])
            state = self.pipeline.advance()
        except Exception as exc:
            self.batch.record_result(call_id, self._failure_category(intent,
                status='CANCELLED' if isinstance(exc, Cancelled) else None))
            self.batch.close_writer_hold(self.task_id, 'ENGINE_APPLICATION_FAILED')
            raise
        category = self._failure_category(intent, status=state['status']) if state['status'] in TERMINAL else None
        self.batch.record_result(call_id, category)
        if state['status'] in TERMINAL:
            self.batch.close_writer_hold(self.task_id, state['status'])
        return state

    def _failure_category(self, intent, *, status=None):
        """Keep the engine's precise category; otherwise use the actual role."""
        identity = intent['identity']['pending_identity']
        coordinator = getattr(self.pipeline.session, 'batch_calls', None)
        if coordinator is not None:
            binding = coordinator._binding(identity['work_item_id'])
            if binding is not None:
                for result in self.pipeline.batch.snapshot()['results']:
                    if result['call_id'] == binding['call_id']:
                        if result['state'] == 'FAILED':
                            return result['category']
                        if result['state'] == 'SUCCESS':
                            return None  # A later-stage stop cannot blame this accepted call.
        if status == 'CANCELLED':
            return 'CANCELLED'
        if status in {'RESOURCE_STOPPED', 'CONTEXT_INSUFFICIENT'}:
            return 'PREFLIGHT_REJECTED'
        return {'PLANNER': 'PLANNING_CONTRACT', 'ANALYSIS': 'ANALYSIS_CONTRACT',
                'WRITER': 'AUTHOR_BINDING'}[identity['role']]

    def _owned_reservations(self, snapshot):
        return snapshot['reservations']

    def _intent_identity(self, pending):
        return {'pending_identity': pending['identity'], 'config_sha256': stable_sha256(self.binding['config'])}

    def _request_material(self, pending, env_file):
        role = pending['identity']['role']
        key = credential(env_file)
        wire = encoded(request_body(self.config, role, pending['messages'])).encode('utf-8')
        if len(wire) > self.config.maximum_wire_utf8_bytes:
            raise ValueError('Full supplier API request exceeds frozen byte limit; no truncation')
        estimate = (Decimal(len(wire)) * self.config.input_usd_per_million_tokens +
            Decimal(self.config.maximum_output_tokens[role]) * self.config.output_usd_per_million_tokens) / Decimal(1000000)
        return wire, key, estimate

    def _reserve_request(self, call_id, identity, estimate, role):
        self.batch.reserve(call_id, self.task_id, identity, estimate, writer=role == 'WRITER')

    def _request_intent(self, pending, wire):
        return {'identity': self._intent_identity(pending),
                'request_id': pending['request_id'], 'request_sha256': hashlib.sha256(wire).hexdigest(),
                'body': json.loads(wire)}

    def _mark_send(self, call_id, identity):
        self.pipeline.session.store.check_cancelled()
        self.pipeline.session.research_control.check_time()
        self.batch.bind_and_mark_send_intent(call_id, self.task_id, identity)

    def _read_supplier_response(self, wire, key, opener, deadline, audit):
        request = urllib.request.Request(self.config.base_url + '/chat/completions', data=wire,
            headers={'Authorization': 'Bearer ' + key, 'Content-Type': 'application/json'}, method='POST')
        with (opener or _opener())(request, timeout=self.config.single_call_timeout_seconds) as response:
            raw = read_with_deadline(response, deadline,
                audit, maximum_bytes=self.pipeline.envelope['maximum_response_utf8_bytes'] + 200000)
            return _redact(json.loads(raw), key)

    def _transport_failed(self):
        pass  # A shared adapter may close its own future, unclaimed hold.

    def _finish_elapsed_stop(self):
        # Include a RESERVED journal recovered from an interruption before send
        # intent. Never release UNKNOWN, SEND_INTENT or reliable settlements.
        for row in self._owned_reservations(self.batch.snapshot()):
            if row['state'] == 'RESERVED':
                self.batch.release_unsent(row['call_id'])
        self.batch.close_writer_hold(self.task_id, 'ELAPSED_TIME_LIMIT')

    def advance(self, *, env_file=None, opener=None, after_receipt=None, before_reserve=None):
        """At most ONE physical request. Call again explicitly to keep driving.

        Raw provider receipt precedes engine submission/validation. A crash after
        receipt reuses it; any claimed send without a receipt is UNKNOWN forever.
        """
        with task_lock(self.directory / 'provider.lock'):
            _check_implementation(self.pipeline.root)
            snapshot = self.batch.snapshot()
            # Reconcile reliable supplier usage even if cancellation arrived
            # during the HTTP request. Cancellation still prevents submission.
            for row in self._owned_reservations(snapshot):
                receipt = self._artifact('receipts', row['call_id'])
                if receipt is not None:
                    self.batch.settle(row['call_id'], receipt['peak_all_miss_estimate_usd'], outcome='SUCCESS')
            self.pipeline.session.store.check_cancelled()
            results = {r['call_id']: r for r in snapshot['results']}
            for row in self._owned_reservations(snapshot):
                call_id = row['call_id']
                if call_id in results and results[call_id]['state'] != 'PENDING':
                    continue
                intent = self._artifact('requests', call_id)
                if intent is None:
                    raise UnsafeResume('Original provider intent missing')
                receipt = self._artifact('receipts', call_id)
                if receipt is not None:
                    self._apply(call_id, intent, receipt)
                    return self.status()
                if row['state'] != 'RESERVED':
                    self.batch.settle(call_id, None, outcome='UNKNOWN')
                    self.batch.record_result(call_id, 'UNKNOWN_EFFECT')
                    raise UnsafeResume('UNKNOWN supplier effect; forbidden to resend')
            state = self.pipeline.advance()
            if state['status'] != 'AWAITING_RESPONSE':
                if state['status'] in TERMINAL:
                    if (state.get('reason') == 'ELAPSED_TIME_LIMIT'
                            or state.get('research', {}).get('stop_reason') == 'ELAPSED_TIME_LIMIT'):
                        self._finish_elapsed_stop()
                    else:
                        self.batch.close_writer_hold(self.task_id, state['status'])
                return self.status()
            pending = state['pending']
            if pending.get('offline_repair_only'):
                raise UnsafeResume('This repair request is offline-only; supplier execution needs a separately implemented and authorized policy')
            role = pending['identity']['role']
            try:
                self.pipeline.session.research_control.check_time()
                wire, key, estimate = self._request_material(pending, env_file)
                if before_reserve is not None:
                    before_reserve(wire)
                intent = self._request_intent(pending, wire)
                call_id = 'provider-' + stable_sha256(intent)
                # Future writer money/slot remains protected for ALL research calls.
                self._artifact('requests', call_id, intent)
                self._reserve_request(call_id, intent['identity'], estimate, role)
                self._mark_send(call_id, intent['identity'])
            except ResearchStop as exc:
                if str(exc) != 'ELAPSED_TIME_LIMIT':
                    raise
                # No send intent was acquired: release only provably unsent
                # reservations. Reliable receipts/UNKNOWN effects above remain.
                self._finish_elapsed_stop()
                self.pipeline.stop_for_elapsed_time()
                return self.status()
            started = datetime.now(timezone.utc).isoformat()
            audit = {}
            deadline = time.monotonic() + self.config.single_call_timeout_seconds
            try:
                provider = self._read_supplier_response(wire, key, opener, deadline, audit)
                text = provider['choices'][0]['message']['content']
                if type(text) is not str:
                    raise ValueError('Supplier response content must be text')
                usage = provider.get('usage') or {}
                cost = usage_cost(usage, self.config)
                receipt = {'binding_sha256': stable_sha256(self.binding), 'identity': intent['identity'],
                    'request_sha256': intent['request_sha256'], 'started_at_utc': started,
                    'finished_at_utc': datetime.now(timezone.utc).isoformat(), 'raw_text': text,
                    'provider_response': provider, 'usage': usage,
                    'peak_all_miss_estimate_usd': str(cost) if cost is not None else None,
                    'amount_semantics': 'CONSERVATIVE_PEAK_ALL_INPUT_CACHE_MISS_NOT_INVOICE'}
                self._artifact('receipts', call_id, receipt)
            except Exception as exc:
                # Never save HTTP error text, request headers, credential or raw
                # exception messages. Unknown effects retain the full reserve.
                _immutable(self.directory / 'failures' / (call_id + '.json'), {
                    'call_id': call_id, 'exception_type': type(exc).__name__,
                    'http_status': exc.code if isinstance(exc, urllib.error.HTTPError) else None,
                    'status': 'UNKNOWN_NO_RESEND'})
                self.batch.settle(call_id, None, outcome='UNKNOWN')
                self.batch.record_result(call_id, 'NETWORK_HTTP')
                self._transport_failed()
                raise UnsafeResume('Supplier request failed/unknown; no automatic resend') from None
            if after_receipt:
                after_receipt()
            self._apply(call_id, intent, receipt)
            return self.status()
