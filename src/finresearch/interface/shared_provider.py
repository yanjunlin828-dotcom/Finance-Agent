"""Explicit shared supplier batches over the original receipt/engine boundary.

Offline fixture transport never reads credentials or creates an HTTP request.
LIVE requires a new task-bound P8 grant plus its final offline admission.
"""
from contextlib import closing
from decimal import Decimal
import json
import hashlib
import sqlite3

from finresearch.contracts.experiment import BatchAuthorization, BatchMemberBudget, SharedSupplierAuthorization
from finresearch.contracts.live_v2 import LiveModelConfig
from finresearch.contracts.metrics import stable_sha256
from finresearch.model.experiment_budget import ExperimentBudget, BatchLimit
from finresearch.model.budget_composition import resource_scenario
from finresearch.model.role_envelope import role_bounds, request_measurement
from finresearch.storage.research_store_v2 import encoded
from finresearch.storage.session_store import UnsafeResume, Cancelled, task_lock
from finresearch.storage.sqlite_uri import readonly_uri
from .deepseek_provider import DeepSeekProvider, credential, _redact
from .pipeline import _check_implementation, _immutable, _read, IMPORTED_CODE

BRIDGE = 'CONTEXT_PIPELINE_DEEPSEEK_SHARED_1'
CORE_TABLES = {'batch', 'reservation', 'member', 'call_result', 'writer_hold'}


def _task_binding(pipeline):
    try:
        with pipeline.session.store.transaction() as conn:
            return conn.execute('SELECT payload,digest,state FROM supplier_binding WHERE id=1').fetchone()
    except sqlite3.DatabaseError as exc:
        raise UnsafeResume('Original shared supplier task authority missing; do not initialize it') from exc


def task_identity(pipeline):
    manifest = pipeline.session.store.task()['manifest']
    return {'task_id': manifest['task_id'], 'source_lock_sha256': stable_sha256(manifest['input_lock']),
            'runtime_sha256': manifest['runtime_sha256'],
            'execution_contract_revision': manifest['execution_contract_revision']}


def open_existing_batch(policy, *, shared=False):
    """No marker/database/table initialization while reopening an old budget."""
    policy = BatchAuthorization.model_validate(policy)
    path = ExperimentBudget.canonical_path(policy)
    marker = path.with_suffix('.policy.json')
    if not path.is_file() or not marker.is_file() or _read(marker) != policy.model_dump(mode='json'):
        raise UnsafeResume('Original shared batch database or policy missing; do not reset')
    with closing(sqlite3.connect(readonly_uri(path), uri=True)) as conn:
        conn.execute('PRAGMA query_only=ON')
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        required = CORE_TABLES | ({'provider_artifact', 'member_budget'} if shared else set())
        row = conn.execute('SELECT policy,digest FROM batch WHERE id=1').fetchone() if 'batch' in tables else None
        if (not required <= tables or row is None or row[1] != stable_sha256(policy.model_dump(mode='json'))
                or json.loads(row[0]) != policy.model_dump(mode='json')):
            raise UnsafeResume('Original shared batch authority damaged; no initialization allowed')
    return ExperimentBudget(path, policy)


class SharedDeepSeekProvider(DeepSeekProvider):
    @classmethod
    def create(cls, pipeline, config, policy, authorization, *, admission=None):
        pipeline._check_profile()
        if not pipeline.profile.reviewed:
            raise ValueError('Shared supplier uses the explicit reviewed profile; legacy producer remains separate')
        _check_implementation(pipeline.root)
        config = LiveModelConfig.model_validate(config)
        policy = BatchAuthorization.model_validate(policy)
        grant = SharedSupplierAuthorization.model_validate(authorization)
        mode = 'LIVE' if grant.execution_mode == 'P8_LIVE_EXPLICIT' else 'OFFLINE_SIMULATED'
        if (grant.pipeline_sha256 != stable_sha256(pipeline.config)
                or grant.task_identity_sha256 != stable_sha256(task_identity(pipeline))
                or grant.profile_sha256 != pipeline.profile.digest
                or grant.model_config_sha256 != stable_sha256(config.model_dump(mode='json'))
                or grant.batch_policy_sha256 != stable_sha256(policy.model_dump(mode='json'))
                or policy.mode != mode or grant.model_config_sha256 not in policy.allowed_model_config_sha256
                or policy.scope_sha256 != stable_sha256(pipeline.config['request']['explicit_scope'])
                or grant.maximum_calls > pipeline.limits.maximum_total_model_calls
                or grant.maximum_calls > policy.maximum_calls or grant.maximum_usd > policy.currency_limit
                or config.model != 'deepseek-flash'):
            raise ValueError('Shared supplier task/profile/model/scope/mode authorization differs')
        if mode == 'LIVE':
            if (not isinstance(admission, dict) or stable_sha256(admission) != grant.p8_admission_sha256
                    or admission.get('purpose') != 'P7_FINAL_OFFLINE_ADMISSION_FOR_NEW_P8_AUTHORIZATION'
                    or admission.get('source_inventory') != IMPORTED_CODE
                    or admission.get('profile_sha256') != pipeline.profile.digest
                    or admission.get('model_config_sha256') != grant.model_config_sha256
                    or admission.get('offline_combination_passed') is not True):
                raise ValueError('Explicit P8 LIVE requires the final matching offline admission')
        elif admission is not None:
            raise ValueError('Offline fixture must not borrow a LIVE admission')
        if set(policy.role_envelopes) != {'PLANNER', 'ANALYSIS', 'WRITER'}:
            raise ValueError('Shared supplier requires all three frozen role envelopes')
        bounds = {role: role_bounds(config, policy.role_envelopes[role], role)
                  for role in ('PLANNER', 'ANALYSIS', 'WRITER')}
        if any(b['errors'] for b in bounds.values()):
            raise ValueError('Configured role/output limits cannot fit the frozen shared envelopes')
        if Decimal(bounds['WRITER']['effective_peak_call_reserve']) > grant.maximum_usd:
            raise ValueError('Member budget cannot protect its authorized maximum writer request')
        open_existing_batch(policy)  # Reject a missing original batch before creating task authority.
        data = {'bridge': BRIDGE, 'pipeline_sha256': stable_sha256(pipeline.config),
                'task_identity': task_identity(pipeline), 'config': config.model_dump(mode='json'),
                'shared_policy': policy.model_dump(mode='json'), 'authorization': grant.model_dump(mode='json'),
                'admission': admission}
        directory = pipeline.directory/'provider'
        with task_lock(pipeline.directory/'shared_provider_init.lock'), task_lock(pipeline.directory/'interface.lock'):
            already_called = pipeline.batch.snapshot()['calls']
            with pipeline.session.store.transaction() as conn:
                conn.execute('CREATE TABLE IF NOT EXISTS supplier_binding (id INTEGER PRIMARY KEY CHECK(id=1), payload TEXT NOT NULL, digest TEXT NOT NULL, state TEXT NOT NULL)')
                row = conn.execute('SELECT payload,digest,state FROM supplier_binding WHERE id=1').fetchone()
                if row is None:
                    if directory.exists() or already_called:
                        raise UnsafeResume('Existing execution cannot retrofit or recreate its supplier authority')
                    conn.execute("INSERT INTO supplier_binding VALUES(1,?,?,'INITIALIZING')", (encoded(data), stable_sha256(data)))
                elif row[1] != stable_sha256(data) or json.loads(row[0]) != data:
                    raise UnsafeResume('Original supplier authorization cannot change or reset')
                state = row[2] if row else 'INITIALIZING'
            directory.mkdir(exist_ok=True)
            _immutable(directory/'binding.json', data)
            _immutable(directory/'identity.json', {'sha256': stable_sha256(data)})
            self = cls._bind_shared(pipeline, data, initialize=state == 'INITIALIZING')
            _immutable(directory/'ready.json', {'sha256': stable_sha256(data)})
            with pipeline.session.store.transaction() as conn:
                conn.execute("UPDATE supplier_binding SET state='READY' WHERE id=1 AND digest=?", (stable_sha256(data),))
            return self

    @classmethod
    def open(cls, pipeline):
        pipeline._check_profile()
        row = _task_binding(pipeline)
        if row is None or row[2] != 'READY' or stable_sha256(json.loads(row[0])) != row[1]:
            raise UnsafeResume('Original shared supplier authority missing or initialization incomplete')
        data = json.loads(row[0])
        self = cls._bind_shared(pipeline, data, initialize=False)
        # These are exports of the original DB authority, never a replacement.
        _immutable(self.directory/'binding.json', data)
        _immutable(self.directory/'identity.json', {'sha256': stable_sha256(data)})
        _immutable(self.directory/'ready.json', {'sha256': stable_sha256(data)})
        self._check_binding()
        return self

    @classmethod
    def _bind_shared(cls, pipeline, data, *, initialize):
        if (data['bridge'] != BRIDGE or data['pipeline_sha256'] != stable_sha256(pipeline.config)
                or data['task_identity'] != task_identity(pipeline)):
            raise UnsafeResume('Shared supplier task/source binding changed')
        self = cls()
        self.pipeline, self.binding, self.directory = pipeline, data, pipeline.directory/'provider'
        self.config = LiveModelConfig.model_validate(data['config'])
        self.grant = SharedSupplierAuthorization.model_validate(data['authorization'])
        self.task_id = 'supplier-' + stable_sha256(data)[:32]
        self.batch = open_existing_batch(data['shared_policy'], shared=not initialize)
        self.member_limit = BatchMemberBudget(member_id=self.task_id, member_kind='FULL_TASK',
            batch_policy_sha256=self.batch.policy_sha256, member_identity_sha256=stable_sha256(data),
            currency_limit=self.grant.maximum_usd, maximum_calls=self.grant.maximum_calls,
            authorization_reference=self.grant.authorization_reference)
        if initialize:
            with self.batch.transaction() as conn:
                conn.execute('CREATE TABLE IF NOT EXISTS provider_artifact (kind TEXT, id TEXT, payload TEXT NOT NULL, digest TEXT NOT NULL, PRIMARY KEY(kind,id))')
            self._artifact('bindings', data['pipeline_sha256'], data)
            writer = role_bounds(self.config, self.batch.policy.role_envelopes['WRITER'], 'WRITER')
            self.batch.initialize_member_budget(data, self.member_limit,
                writer_identity={'provider_binding': stable_sha256(data), 'role': 'WRITER'},
                writer_estimate=writer['effective_peak_call_reserve'])
        elif (self._artifact('bindings', data['pipeline_sha256']) != data
                or self.batch.member_budget(self.task_id) != self.member_limit):
            raise UnsafeResume('Original shared member budget or binding missing')
        return self

    def _check_binding(self):
        self.pipeline._check_profile()
        spec = self.pipeline.session.store.task()['manifest'].get('spec')
        if spec is not None and stable_sha256(spec['scope']) != self.batch.policy.scope_sha256:
            raise UnsafeResume('Current accepted scope is outside the frozen shared authorization')
        if (_read(self.directory/'binding.json') != self.binding
                or _read(self.directory/'identity.json') != {'sha256': stable_sha256(self.binding)}
                or _read(self.directory/'ready.json') != {'sha256': stable_sha256(self.binding)}
                or self.binding['pipeline_sha256'] != stable_sha256(self.pipeline.config)
                or self.binding['task_identity'] != task_identity(self.pipeline)
                or self.config.model_dump(mode='json') != self.binding['config']
                or self.grant.model_dump(mode='json') != self.binding['authorization']
                or self.batch.policy.model_dump(mode='json') != self.binding['shared_policy']
                or self.batch.member_budget(self.task_id) != self.member_limit):
            raise UnsafeResume('Frozen shared supplier binding changed')
        row = _task_binding(self.pipeline)
        if (row is None or row[2] != 'READY' or row[1] != stable_sha256(self.binding)
                or json.loads(row[0]) != self.binding):
            raise UnsafeResume('Original task supplier authority differs')

    def status(self):
        self._check_binding()
        result = super().status()
        result.update(provider_execution=BRIDGE, supplier_mode=self.grant.execution_mode,
            member_id=self.task_id, member_budget=self.member_limit.model_dump(mode='json'),
            supplier_network_enabled=self.grant.execution_mode == 'P8_LIVE_EXPLICIT',
            actual_supplier_calls_performed=0 if self.grant.execution_mode == 'OFFLINE_SUPPLIER_FIXTURE' else None)
        stop = self._artifact('supplier_stop', self.task_id)
        if stop is not None:
            result.update(supplier_status='STOPPED', supplier_stop=stop, automatic_retry=False)
        return result

    @staticmethod
    def _incomplete_category(receipt):
        reason = receipt['provider_response']['choices'][0].get('finish_reason')
        if reason == 'length':
            return 'OUTPUT_LENGTH'
        if not receipt['raw_text'].strip():
            return 'EMPTY_OUTPUT'
        return None

    def _finish_supplier_stop(self, stop):
        call_id = stop['call_id']
        receipt = self._artifact('receipts', call_id)
        intent = self._artifact('requests', call_id)
        if (receipt is None or intent is None or stable_sha256(receipt) != stop['receipt_sha256']
                or self._incomplete_category(receipt) != stop['category']
                or receipt['identity'] != intent['identity']
                or receipt['binding_sha256'] != stable_sha256(self.binding)
                or receipt['request_sha256'] != intent['request_sha256']):
            raise UnsafeResume('Original incomplete supplier response authority missing or changed')
        self.batch.settle(call_id, receipt['peak_all_miss_estimate_usd'], outcome='SUCCESS')
        self.batch.record_result(call_id, stop['category'])
        self.batch.close_writer_hold(self.task_id, stop['category'])

    def _apply(self, call_id, intent, receipt):
        category = self._incomplete_category(receipt)
        if category is None:
            return super()._apply(call_id, intent, receipt)
        # Save a recoverable supplier stop BEFORE classification. The original
        # reliable receipt remains billable; no response enters the engine.
        stored = self._artifact('receipts', call_id)
        stop = {'call_id': call_id, 'category': category, 'receipt_sha256': stable_sha256(stored),
                'request_id': intent['request_id'], 'automatic_retry': False,
                'engine_submission': 'WITHHELD_INCOMPLETE_SUPPLIER_OUTPUT'}
        self._artifact('supplier_stop', self.task_id, stop)
        self._finish_supplier_stop(stop)
        return self.pipeline.status()

    def _owned_reservations(self, snapshot):
        return [row for row in snapshot['reservations'] if row['task_id'] == self.task_id]

    def _intent_identity(self, pending):
        return {**super()._intent_identity(pending), 'member_id': self.task_id,
                'batch_policy_sha256': self.batch.policy_sha256, 'binding_sha256': stable_sha256(self.binding)}

    def _request_material(self, pending, env_file):
        self._check_binding()
        role = pending['identity']['role']
        bounds = role_bounds(self.config, self.batch.policy.role_envelopes[role], role)
        measured = request_measurement(self.config, role, pending['messages'], bounds)
        _immutable(self.directory/'preflight'/(pending['request_id']+'.json'), measured)
        if not measured['fits']:
            raise ValueError('Actual supplier request exceeds its effective frozen role envelope')
        from finresearch.model.live_v2 import request_body
        wire = encoded(request_body(self.config, role, pending['messages'])).encode('utf-8')
        current = self._current_resources(pending, wire, measured, self.batch.snapshot())
        if current['errors']:
            raise BatchLimit('SHARED_REQUEST_PREFLIGHT:' + ','.join(current['errors']))
        key = credential(env_file) if self.grant.execution_mode == 'P8_LIVE_EXPLICIT' else None
        return wire, key, Decimal(measured['reservation_upper_bound'])

    def _bounds(self):
        return {r: role_bounds(self.config, self.batch.policy.role_envelopes[r], r)
                for r in ('PLANNER', 'ANALYSIS', 'WRITER')}

    def _current_resources(self, pending, wire, measured, snapshot):
        role = pending['identity']['role']
        intent = self._request_intent(pending, wire)
        return resource_scenario(self.batch.policy, self.member_limit, snapshot, self._bounds(),
            {r: int(r == role) for r in ('PLANNER', 'ANALYSIS', 'WRITER')},
            task_call_limit=self.pipeline.limits.maximum_total_model_calls,
            request=measured, role=role, call_id='provider-' + stable_sha256(intent))

    def resource_preflight(self):
        """Read current state only; do not advance, reserve, read keys or send."""
        self._check_binding()
        from finresearch.model.live_v2 import request_body
        state = self.pipeline.status()
        snapshot = self.batch.snapshot()
        bounds = self._bounds()
        spec = self.pipeline.session.store.task()['manifest'].get('spec')
        companies = (self.pipeline.config['request']['explicit_scope']['companies'] if spec is None else
            [c for c in spec['scope']['companies'] if any(c in i['company_ids'] for i in spec['answer_items'])])
        pending = state.get('pending') if state['status'] == 'AWAITING_RESPONSE' else None
        current = measured = None
        if pending is not None:
            role = pending['identity']['role']
            measured = request_measurement(self.config, role, pending['messages'], bounds[role])
            wire = encoded(request_body(self.config, role, pending['messages'])).encode('utf-8')
            current = self._current_resources(pending, wire, measured, snapshot)
        # These are explicit fresh-cycle scenarios, not an inferred remaining
        # financial plan. Already performed research is not silently subtracted.
        rounds = self.pipeline.session.runtime.maximum_rounds
        schedules = {'fresh_initial_cycle': {'PLANNER': int(spec is None), 'ANALYSIS': len(companies), 'WRITER': 1},
                     'fresh_cycle_with_all_configured_rechecks': {
                         'PLANNER': int(spec is None), 'ANALYSIS': len(companies) * (1 + rounds), 'WRITER': 1}}
        scenarios = {name: resource_scenario(self.batch.policy, self.member_limit, snapshot, bounds, schedule,
            task_call_limit=self.pipeline.limits.maximum_total_model_calls) for name, schedule in schedules.items()}
        return {'purpose': 'SHARED_RESOURCE_PREFLIGHT_NOT_AUTHORIZATION',
            'engine_status': state['status'], 'source_and_profile_bound': True,
            'time_budget': self.pipeline.session.research_control.time_snapshot(),
            'config_sha256': stable_sha256(self.binding['config']), 'batch_policy_sha256': self.batch.policy_sha256,
            'member_id': self.task_id, 'roles': bounds, 'request': measured, 'current_request': current,
            'applicable_companies': companies,
            'company_scope_semantics': 'PROVISIONAL_EXPLICIT_SCOPE' if spec is None else 'ACCEPTED_SPEC_ANSWER_ITEM_COMPANIES',
            'configured_maximum_incremental_rounds': rounds, 'scenarios': scenarios,
            'completion_guaranteed': False, 'send_permission': False, 'provider_usage': None,
            'note': 'Fresh-cycle scenarios include new research for every listed company. They are not remaining-work estimates; actual routing and final atomic ledger checks remain authoritative.'}

    def _reserve_request(self, call_id, identity, estimate, role):
        self.batch.reserve(call_id, self.task_id, identity, estimate,
            writer=role == 'WRITER', member_budget=self.member_limit)

    def _mark_send(self, call_id, identity):
        with task_lock(self.directory/'supplier_gate.lock'):
            self.pipeline.session.store.check_cancelled()
            self.pipeline.session.research_control.check_time()
            self.batch.bind_and_mark_send_intent(call_id, self.task_id, identity, member_budget=self.member_limit)

    def _read_supplier_response(self, wire, key, opener, deadline, audit):
        if self.grant.execution_mode == 'P8_LIVE_EXPLICIT':
            return super()._read_supplier_response(wire, key, opener, deadline, audit)
        # A trusted fixture receives a JSON body only: no Request, URL, headers,
        # environment key, network opener or fallback to the real transport.
        response = opener(json.loads(wire))
        raw = encoded(response).encode('utf-8')
        if len(raw) > self.pipeline.envelope['maximum_response_utf8_bytes'] + 200000:
            raise ValueError('Offline fixture response exceeds the original response envelope')
        return _redact(json.loads(raw), None)

    def _artifact(self, kind, call_id, data=None):
        if data is not None and kind == 'receipts':
            data = {**data, 'supplier_mode': self.grant.execution_mode}
            if self.grant.execution_mode == 'OFFLINE_SUPPLIER_FIXTURE':
                data['amount_semantics'] = 'OFFLINE_FIXTURE_SIMULATED_USAGE_NOT_SUPPLIER_BILL'
        return super()._artifact(kind, call_id, data)

    def _transport_failed(self):
        self.batch.close_writer_hold(self.task_id, 'SUPPLIER_FAILED_OR_UNKNOWN')

    def advance(self, *, env_file=None, opener=None, fixture_sender=None, after_receipt=None,
                fixture_request_sha256=None):
        self._check_binding()
        if self.grant.execution_mode == 'OFFLINE_SUPPLIER_FIXTURE':
            if env_file is not None or opener is not None or not callable(fixture_sender):
                raise ValueError('Offline supplier requires an explicit fixture sender, without credentials/opener')
            opener = fixture_sender
        elif fixture_sender is not None:
            raise ValueError('LIVE supplier cannot borrow an offline fixture sender')
        if fixture_request_sha256 is not None:
            if (self.grant.execution_mode != 'OFFLINE_SUPPLIER_FIXTURE'
                    or not isinstance(fixture_request_sha256, str) or len(fixture_request_sha256) != 64
                    or any(c not in '0123456789abcdef' for c in fixture_request_sha256)):
                raise ValueError('Fixture wire digest is only valid for an explicit offline response')
        def validate_fixture(wire):
            if fixture_request_sha256 is not None and hashlib.sha256(wire).hexdigest() != fixture_request_sha256:
                raise ValueError('Offline fixture wire digest differs from the current actual request')
        with task_lock(self.directory/'provider.lock'):
            stop = self._artifact('supplier_stop', self.task_id)
            if stop is not None:
                self._finish_supplier_stop(stop)
                return self.status()
        try:
            return super().advance(env_file=env_file, opener=opener, after_receipt=after_receipt,
                                   before_reserve=validate_fixture)
        except Cancelled:
            # The base provider lock has unwound. Only now can a no-receipt
            # claimed request be classified uncertain rather than still active.
            with task_lock(self.directory/'provider.lock'):
                self._finish_cancelled()
            return self.status()

    def _finish_cancelled(self):
        snapshot = self.batch.snapshot()
        results = {r['call_id']: r for r in snapshot['results']}
        for row in self._owned_reservations(snapshot):
            call_id = row['call_id']
            if row['state'] == 'RESERVED':
                self.batch.release_unsent(call_id)
                continue
            if row['state'] == 'RELEASED':
                continue
            receipt = self._artifact('receipts', call_id)
            if receipt is not None:
                self.batch.settle(call_id, receipt['peak_all_miss_estimate_usd'], outcome='SUCCESS')
                category = 'CANCELLED'
            elif row['state'] == 'SEND_INTENT' or row['outcome'] == 'UNKNOWN':
                self.batch.settle(call_id, None, outcome='UNKNOWN')
                category = 'UNKNOWN_EFFECT'
            else:
                raise UnsafeResume('Original reliable supplier receipt missing during cancellation')
            if call_id not in results or results[call_id]['state'] == 'PENDING':
                self.batch.record_result(call_id, category)
        self.batch.close_writer_hold(self.task_id, 'USER_CANCELLED')

    def cancel(self):
        self._check_binding()
        with task_lock(self.directory/'supplier_gate.lock'):
            self.pipeline.cancel()
            for row in self._owned_reservations(self.batch.snapshot()):
                if row['state'] == 'RESERVED':
                    self.batch.release_unsent(row['call_id'])
            self.batch.close_writer_hold(self.task_id, 'USER_CANCELLED')
        return self.status()
