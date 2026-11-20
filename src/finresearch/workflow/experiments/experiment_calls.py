"""Opt-in batch + task budget protocol over the existing sole action journal.

Lock order: task OS lock, then ONE SQLite transaction at a time. No nested
batch/task/budget DB locks, no distributed-transaction claim. A durable send
intent is irreversible; uncertain calls can only retain cost and stop.
"""
from decimal import Decimal
import hashlib
import json

from finresearch.contracts.experiment import BatchAuthorization
from finresearch.contracts.metrics import stable_sha256
from finresearch.contracts.research_v2 import CallReceiptV2
from finresearch.contracts.research_v2 import BudgetReservation
from finresearch.model.probe_guard import redact_sensitive
from finresearch.storage.research_store_v2 import encoded, CommitConflict
from finresearch.storage.session_store import UnsafeResume, Cancelled, task_lock


def attach_batch(session, batch, *, _stage=None):
    """Explicit new execution only; never retrofit already-called old tasks."""
    if not isinstance(batch.policy, BatchAuthorization):
        raise ValueError('C1调用需要冻结的BatchAuthorization，旧原型不授权执行')
    expected_mode = 'LIVE' if session.runtime.live_enabled else 'OFFLINE_SIMULATED'
    session.codec.require_stage('BATCH_CALL', live=session.runtime.live_enabled)
    if batch.policy.mode != expected_mode:
        raise ValueError('真实与模拟批次不得混用')
    if _stage is not None or session.store.task()['manifest'].get('context_writer_stage') or session.store.task()['manifest'].get('context_semantic_review_stage'):
        from finresearch.workflow.writing.context_writer_stage import ContextWriterSession
        from finresearch.workflow.review.context_semantic_execution import SemanticReviewSession
        if type(session) not in {ContextWriterSession,SemanticReviewSession} or _stage != session.stage_envelope:
            raise ValueError('C6阶段任务必须通过原冻结专项适配器绑定，不允许普通任务旁路')
    binding = {'batch_id': batch.policy.batch_id, 'policy_sha256': batch.policy_sha256,
        'ledger_path': str(batch.path.resolve())}
    with task_lock(session.lock_path):
        with session.store.transaction() as conn:
            conn.execute('CREATE TABLE IF NOT EXISTS experiment_batch (id INTEGER PRIMARY KEY CHECK(id=1), payload TEXT NOT NULL, digest TEXT NOT NULL)')
            conn.execute('CREATE TABLE IF NOT EXISTS experiment_call (work_id TEXT PRIMARY KEY, payload TEXT NOT NULL, digest TEXT NOT NULL)')
            row = conn.execute('SELECT payload,digest FROM experiment_batch WHERE id=1').fetchone()
            if row:
                if row[1] != stable_sha256(binding) or json.loads(row[0]) != binding:
                    raise UnsafeResume('任务已绑定另一批次，禁止重置授权')
            elif conn.execute('SELECT 1 FROM action WHERE name IN (\'V2_OFFLINE_FIXTURE\',\'V2_LIVE_MODEL\')').fetchone():
                raise UnsafeResume('已有调用的旧任务不能补绑新批次或强续历史')
            else:
                conn.execute('INSERT INTO experiment_batch VALUES(1,?,?)', (encoded(binding), stable_sha256(binding)))
        manifest = session.store.task()['manifest']
        if _stage is None:
            member = {k: manifest[k] for k in ('task_id', 'input_lock', 'runtime_sha256', 'execution_contract_revision')}
            member['task_directory'] = str(session.directory)
            batch.register_member(manifest['task_id'], 'FULL_TASK', member)
        else:
            from finresearch.workflow.writing.context_writer_stage import ContextWriterSession
            from finresearch.workflow.review.context_semantic_execution import SemanticReviewSession
            if type(session) not in {ContextWriterSession,SemanticReviewSession} or _stage != session.stage_envelope:
                raise ValueError('仅C6冻结专项可绑定阶段批次成员')
            # A semantic stage can recover an already reliable receipt after
            # its deadline. Fresh calls revalidate in its explicit Session.
            if type(session) is ContextWriterSession:session.check_parent()
            batch.register_member(_stage['identity']['experiment_id'], 'STAGE_EXPERIMENT', _stage['identity'])
    session.batch_calls = BatchCalls(session, batch, binding)
    return session.batch_calls


def require_batch_attachment(session, *, for_execution=False):
    """All LIVE execution requires C1; unsent task preparation remains possible.

    Reading historical tasks uses separate read-only projections. This guard
    never retrofits an unbound old call with a new authorization.
    """
    stage = session.store.task()['manifest'].get('context_writer_stage')
    if stage is not None:
        from finresearch.workflow.writing.context_writer_stage import ContextWriterSession
        if (type(session) is not ContextWriterSession or stage.get('adapter') != 'context-writer-1-offline'
                or stage.get('stage_id') != session.stage_envelope['stage_id']):
            raise UnsafeResume('C6阶段任务须原专项适配器重验父输入，禁止普通Session旁路')
    review = session.store.task()['manifest'].get('context_semantic_review_stage')
    if review is not None:
        from finresearch.workflow.review.context_semantic_execution import SemanticReviewSession,ADAPTER
        if (type(session) is not SemanticReviewSession or review.get('adapter') != ADAPTER
                or review.get('stage_id') != session.stage_envelope['stage_id']):
            raise UnsafeResume('Semantic review requires its original explicit stage session')
    with session.store.transaction() as conn:
        exists = conn.execute("SELECT 1 FROM sqlite_master WHERE name='experiment_batch'").fetchone()
        row = conn.execute('SELECT payload,digest FROM experiment_batch WHERE id=1').fetchone() if exists else None
    if row:
        coordinator = getattr(session, 'batch_calls', None)
        if (coordinator is None or row[1] != stable_sha256(coordinator.binding)
                or json.loads(row[0]) != coordinator.binding):
            raise UnsafeResume('任务绑定批次，须先恢复同一授权账本，禁止绕过费用约束')
    elif session.runtime.live_enabled and (for_execution or session.codec.capabilities.context):
        raise UnsafeResume('LIVE执行必须先绑定明确授权批次；历史未绑定任务只读')


class BatchCalls:
    def __init__(self, session, batch, binding):
        self.session, self.batch, self.binding = session, batch, binding
        self._send_permit = None

    def _member(self):
        stage = getattr(self.session, 'stage_envelope', None)
        if stage is not None:
            from finresearch.workflow.writing.context_writer_stage import ContextWriterSession
            from finresearch.workflow.review.context_semantic_execution import SemanticReviewSession
            if type(self.session) not in {ContextWriterSession,SemanticReviewSession}:
                raise UnsafeResume('Stage budget requires the original explicit writer session')
            return stage['identity']['experiment_id'], stage.get('member_budget')
        return self.session.store.task()['manifest']['task_id'], None

    def _full_research(self):
        return (self.session.research_control is not None
            and not self.session.store.task()['manifest'].get('context_writer_stage'))

    def _ensure_writer_hold(self):
        if not self._full_research():
            return  # Existing C1 one-call fixtures and C6 writer-only stages.
        s, p = self.session, self.batch.policy
        envelope = p.role_envelopes.get('WRITER')
        if envelope is None:
            raise ValueError('Full research requires an explicitly authorized writer envelope')
        limits = s.research_control.limits
        if s.runtime.live_enabled:
            config = s.runtime.model_config_public
            if config.maximum_output_tokens['WRITER'] > envelope.maximum_output_tokens:
                raise ValueError('Writer output configuration exceeds the frozen batch envelope')
            estimate = (Decimal(min(config.maximum_wire_utf8_bytes, envelope.maximum_wire_utf8_bytes))
                * config.input_usd_per_million_tokens
                + Decimal(config.maximum_output_tokens['WRITER']) * config.output_usd_per_million_tokens) / Decimal(1000000)
            estimate = min(estimate, limits.writer_reserved_cost, envelope.maximum_call_reserve)
        else:
            estimate = limits.estimated_cost_per_call
            if estimate > min(limits.writer_reserved_cost, envelope.maximum_call_reserve):
                raise ValueError('Offline writer estimate exceeds its frozen envelope')
        manifest = s.store.task()['manifest']
        identity = {'task_id': manifest['task_id'], 'runtime_sha256': manifest['runtime_sha256'],
            'batch_policy_sha256': self.batch.policy_sha256,
            'task_budget_sha256': s.research_control.budget.config_sha, 'estimate': str(estimate)}
        return self.batch.ensure_writer_hold(manifest['task_id'], identity, estimate)

    def preflight(self, identity, messages):
        """Persist public measurements before reservation or send intent.

        Scope/model admission remains _identity's responsibility. This report
        is an as-of snapshot, never a reusable transport permission.
        """
        if not self._full_research() or not self.session.runtime.live_enabled:
            return None
        from finresearch.model.role_envelope import preflight
        from finresearch.workflow.orchestration.session_executor import atomic_artifact
        s = self.session
        manifest = s.store.task()['manifest']
        spec = manifest.get('spec') or manifest['draft']
        scope = spec.get('scope') or spec['request']['explicit_scope']
        report = preflight(s.runtime.model_config_public, self.batch.policy, s.research_control.limits,
            company_count=len(scope['companies']), task_calls_used=s.research_control.budget.total_calls,
            batch_snapshot=self.batch.snapshot(), messages=messages, role=identity.role)
        report['packet_identity'] = identity.model_dump(mode='json')
        digest = stable_sha256(report)
        atomic_artifact(s.directory / 'role_preflight' / (digest + '.json'), encoded(report))
        return report

    def writer_resources(self):
        if not self._full_research():
            return None
        s = self.session
        result = self.batch.writer_readiness(s.store.task()['manifest']['task_id'])
        # Reconciliation of an existing reliable writer receipt is not another
        # send and must remain possible even when the batch has since closed.
        with s.store.transaction() as conn:
            exists = conn.execute("SELECT 1 FROM sqlite_master WHERE name='article_artifact'").fetchone()
            freeze = conn.execute("SELECT payload FROM article_artifact WHERE name='freeze'").fetchone() if exists else None
            if freeze:
                from finresearch.workflow.writing.context_writer_repair_ingress import effective_freeze
                effective = effective_freeze(conn, json.loads(freeze[0]))
        if freeze:
            receipt = s.store.work(effective['work_item_id'])['receipt']
            if receipt is not None:
                result = {**result, 'available': True, 'blockers': [],
                    'recovery': 'RELIABLE_RECEIPT_ONLY_NO_NEW_SEND'}
        return result

    def check_research_capacity(self):
        if self._full_research():
            self.batch.check_research_capacity(self.session.store.task()['manifest']['task_id'])

    def close_writer_hold(self, reason):
        if self._full_research():
            self.batch.close_writer_hold(self.session.store.task()['manifest']['task_id'], reason)

    def _binding(self, work_id):
        with self.session.store.transaction() as conn:
            row = conn.execute('SELECT payload,digest FROM experiment_call WHERE work_id=?', (work_id,)).fetchone()
        if row is None:
            return None
        payload = json.loads(row[0])
        if stable_sha256(payload) != row[1]:
            raise UnsafeResume('批次调用绑定损坏')
        return payload

    def _budget(self, supplied=None):
        control = self.session.research_control
        budget = control.budget if control else supplied
        if budget is None or control and supplied is not None and supplied is not budget:
            raise ValueError('批次不替代原任务预算；必须绑定同一任务预算')
        if (budget.config.get('provider') == 'OFFLINE_FIXTURE') == self.session.runtime.live_enabled:
            raise ValueError('任务预算模式与批次不匹配')
        self.session.store.bind_budget(budget.config_sha)
        return budget

    def _identity(self, identity, messages, estimate, wire, output_tokens):
        if not estimate.is_finite() or estimate < 0:
            raise ValueError('调用估价必须为有限非负数')
        if stable_sha256(messages) != identity.prompt_sha256:
            raise UnsafeResume('实际消息摘要不匹配')
        policy = self.batch.policy
        envelope = policy.role_envelopes.get(identity.role)
        task = self.session.store.task()['manifest']
        spec = task.get('spec') or task.get('draft')
        scope = spec.get('scope') or spec.get('request', {}).get('explicit_scope')
        scope_sha = stable_sha256(scope)
        if (envelope is None or identity.model_config_sha256 not in policy.allowed_model_config_sha256
                or scope is None or scope_sha != policy.scope_sha256):
            raise ValueError('模型、角色或研究范围不在冻结批次内')
        if (len(wire) > envelope.maximum_wire_utf8_bytes or output_tokens > envelope.maximum_output_tokens
                or estimate > envelope.maximum_call_reserve):
            raise ValueError('调用请求超过冻结角色包络')
        return {'packet_identity': identity.model_dump(mode='json'), 'batch': self.binding,
            'request_sha256': hashlib.sha256(wire).hexdigest(), 'wire_utf8_bytes': len(wire),
            'maximum_output_tokens': output_tokens, 'scope_sha256': scope_sha,
            'task_budget_sha256': self._active_budget.config_sha}

    def claim_transport(self, identity, wire):
        """Live transport may consume a one-shot in-process permit only."""
        expected = (stable_sha256(identity.model_dump(mode='json')), hashlib.sha256(wire).hexdigest())
        if self._send_permit != expected:
            raise UnsafeResume('真实发送缺少批次一次性发送意图，禁止旁路或重发')
        self._send_permit = None

    def _reconcile(self, binding, receipt, budget, hooks):
        identity = receipt['identity']
        if (identity != binding['identity']['packet_identity']
                or binding['identity']['batch'] != self.binding
                or binding['identity']['task_budget_sha256'] != budget.config_sha):
            raise UnsafeResume('可靠回执与批次身份不一致')
        call_id = binding['call_id']
        original = budget.read_bound_call(call_id, stable_sha256(binding['identity']))
        if BudgetReservation.model_validate(original).model_dump(mode='json') != receipt['reservation']:
            raise UnsafeResume('可靠回执不是该调用唯一任务预留，禁止错账结算')
        row = next((r for r in self.batch.snapshot()['reservations'] if r['call_id'] == call_id), None)
        if not row or row['identity'] != stable_sha256(binding['identity']) or row['state'] not in {'SEND_INTENT', 'UNKNOWN', 'SETTLED'}:
            raise UnsafeResume('可靠回执缺少对应批次发送身份')
        # Validate through the original durable receipt check, never trust a
        # caller-supplied object. This also repairs the journal after save/exit.
        name = 'V2_LIVE_MODEL' if self.session.runtime.live_enabled else 'V2_OFFLINE_FIXTURE'
        self.session.store.adopt_receipt(name, identity, receipt)
        cost = None if receipt['actual_cost'] is None else Decimal(receipt['actual_cost'])
        budget.settle_bound_call(call_id, stable_sha256(binding['identity']), cost)
        if hooks.get('after_task_settlement'):
            hooks['after_task_settlement']()
        self.batch.settle(call_id, cost, outcome='SUCCESS')
        self.batch.begin_validation(call_id)
        if hooks.get('after_batch_settlement'):
            hooks['after_batch_settlement']()
        return receipt

    def call(self, work_id, *, callback=None, simulation_budget=None, estimated_cost=Decimal('0'),
             client=None, messages=None, **hooks):
        s = self.session
        with task_lock(s.lock_path):
            identity, _ = s._packet(work_id)
            self._active_budget = budget = self._budget(simulation_budget)
            saved = s.store.work(work_id)['receipt']
            binding = self._binding(work_id)
            if saved is not None:
                if binding is None:
                    raise UnsafeResume('旧回执没有批次调用绑定，禁止补造')
                return self._reconcile(binding, saved, budget, hooks)
            s._check_inputs(allow_planning=identity.role == 'PLANNER')
            if identity.input_revision != s.store.revision:
                raise CommitConflict('批次调用资料包已过期')
            repair_output_tokens = None
            if identity.role == 'ANALYSIS':
                from finresearch.workflow.candidates.context_repair_ingress import guard_call
                repair_output_tokens = guard_call(s, identity)
                from finresearch.workflow.review.context_semantic_execution import SemanticReviewSession
                if type(s) is SemanticReviewSession:
                    repair_output_tokens = s.review_output_cap(identity)
            elif identity.role == 'WRITER':
                from finresearch.workflow.writing.context_writer_repair_ingress import guard_call
                repair_output_tokens = guard_call(s, identity)
            control = s.research_control
            if control:
                control.check_time()
            if identity.role == 'WRITER':
                if control is None:
                    raise ValueError('作者必须绑定原U4停止与预算')
                from finresearch.storage.article_store_v2 import ArticleStoreV2
                ledger = ArticleStoreV2(s)
                with s.store.transaction() as conn:
                    if ledger.check(conn) != identity.model_dump(mode='json'):
                        raise CommitConflict('作者不是唯一冻结调用身份')
                stopped = control.cursor.load()
                if (stopped['phase'] != 'STOPPED' or stopped['result']['status'] not in {'READY_FOR_WRITER', 'LIMITED_READY_FOR_WRITER'}
                        or stopped['expected_revision'] != identity.input_revision
                        or stopped['result']['research_revision'] != identity.input_revision):
                    raise CommitConflict('作者必须沿用原U4合法停止与revision')
            live = s.runtime.live_enabled
            if live:
                from finresearch.model.live_v2 import LiveJsonTransport, model_identity
                if type(client) is not LiveJsonTransport or client.session is not s or client.role != identity.role:
                    raise ValueError('真实客户端与任务/角色不匹配')
                if identity.model_config_sha256 != stable_sha256(model_identity(s, {})):
                    raise UnsafeResume('真实模型配置不匹配')
                report = self.preflight(identity, messages)
                if report is not None and not report['ready']:
                    raise ValueError('角色配置/实际消息预检失败；拒绝发送：' + encoded(report['errors'] or report['request']['errors']))
                wire, estimate = client.prepare(identity, messages)
                output_tokens = client.config.maximum_output_tokens[identity.role]
            else:
                if callback is None:
                    raise ValueError('离线调用必须提供显式fixture')
                if messages is None:
                    folder = {'PLANNER': 'planner_messages', 'ANALYSIS': 'analysis_messages', 'WRITER': 'author_messages'}[identity.role]
                    messages = json.loads((s.directory / folder / (identity.prompt_sha256 + '.json')).read_text(encoding='utf-8'))
                wire = encoded(messages).encode('utf-8')
                estimate = control.limits.estimated_cost_per_call if control else Decimal(estimated_cost)
                if identity.role not in self.batch.policy.role_envelopes:
                    raise ValueError('角色不在冻结批次内')
                output_tokens = self.batch.policy.role_envelopes[identity.role].maximum_output_tokens
                if repair_output_tokens is not None:
                    output_tokens = min(output_tokens, repair_output_tokens)
            frozen = self._identity(identity, messages, estimate, wire, output_tokens)
            call_id = stable_sha256({'task_id': s.store.task()['manifest']['task_id'], 'identity': frozen})
            expected = {'call_id': call_id, 'identity': frozen}
            if binding is not None and binding != expected:
                raise UnsafeResume('调用输入或批次身份变化，须使用新实验')
            self._ensure_writer_hold()
            member_id, member_budget = self._member()
            self.batch.reserve(call_id, member_id, frozen, estimate,
                writer=identity.role == 'WRITER', member_budget=member_budget)
            if hooks.get('after_batch_reservation'):
                hooks['after_batch_reservation']()
            with s.store.transaction() as conn:
                old = conn.execute('SELECT digest FROM experiment_call WHERE work_id=?', (work_id,)).fetchone()
                if old and old[0] != stable_sha256(expected):
                    raise UnsafeResume('任务动作绑定冲突')
                conn.execute('INSERT OR IGNORE INTO experiment_call VALUES(?,?,?)', (work_id, encoded(expected), stable_sha256(expected)))
            if hooks.get('after_task_binding'):
                hooks['after_task_binding']()
            probe = ('live' if live else 'offline') + ('_writer' if identity.role == 'WRITER' else '')
            reservation = budget.bound_call(call_id, stable_sha256(frozen), estimate,
                probe_id=probe, writer=identity.role == 'WRITER')
            if hooks.get('after_reservation'):
                hooks['after_reservation']()
            name = 'V2_LIVE_MODEL' if live else 'V2_OFFLINE_FIXTURE'
            arguments = identity.model_dump(mode='json')

            def invoke():
                s._check_inputs(allow_planning=identity.role == 'PLANNER')
                if control:
                    control.check_time()
                if repair_output_tokens is not None:
                    guard_call(s, identity)
                if identity.role == 'WRITER':
                    with s.store.transaction() as conn:
                        ledger.check(conn)
                        conn.execute("UPDATE stage_status SET article='RUNNING' WHERE id=1")
                self.batch.bind_and_mark_send_intent(call_id, member_id, frozen, member_budget=member_budget)
                if hooks.get('after_send_intent'):
                    hooks['after_send_intent']()
                if live:
                    self._send_permit = (stable_sha256(arguments), hashlib.sha256(wire).hexdigest())
                    response, audit, cost = client.send(identity, wire)
                    from finresearch.contracts.live_v2 import LiveCallReceiptV2
                    receipt = LiveCallReceiptV2(identity=identity, response=response, reservation=reservation,
                        actual_cost=cost, transport_audit=audit).model_dump(mode='json')
                else:
                    cost = control.limits.simulated_actual_cost_per_call if control else Decimal('0')
                    receipt = CallReceiptV2(identity=identity, response=redact_sensitive(callback()), reservation=reservation,
                        actual_cost=cost, mode='OFFLINE_FIXTURE').model_dump(mode='json')
                s.store.record_receipt(work_id, receipt)
                if hooks.get('after_receipt'):
                    hooks['after_receipt']()
                return receipt

            try:
                receipt = s.store.call(name, arguments, invoke, external_model=True, maximum_attempts=1,
                    after_commit=(lambda _: hooks['after_journal']()) if hooks.get('after_journal') else None)
            except Exception as exc:
                known = s.store.work(work_id)['receipt']
                if known is not None:
                    self._reconcile(expected, known, budget, {})
                    if isinstance(exc, Cancelled):
                        self.batch.record_result(call_id, 'CANCELLED')
                else:
                    state = next(r for r in self.batch.snapshot()['reservations'] if r['call_id'] == call_id)['state']
                    if state in {'SEND_INTENT', 'UNKNOWN'}:
                        self.batch.settle(call_id, None, outcome='UNKNOWN')
                        from finresearch.model.live_v2 import LiveTransportFailure
                        self.batch.record_result(call_id, 'NETWORK_HTTP' if isinstance(exc, LiveTransportFailure) else 'UNKNOWN_EFFECT')
                        s.store.block_uncertain(work_id, name, arguments)
                raise
            finally:
                self._send_permit = None
            return self._reconcile(expected, receipt, budget, hooks)

    def result(self, work_id, category=None):
        """Business acceptance is distinct from a received/paid model response."""
        binding = self._binding(work_id)
        if binding is None:
            raise UnsafeResume('缺少批次结果绑定')
        receipt = self.session.store.work(work_id)['receipt']
        if receipt is None:
            raise UnsafeResume('没有可靠回执不能认定业务成功')
        audit = receipt.get('transport_audit', {})
        text = receipt.get('response', {}).get('raw_text')
        if audit.get('finish_reason') == 'length':
            category = 'OUTPUT_LENGTH'
        elif isinstance(text, str) and not text.strip():
            category = 'EMPTY_OUTPUT'
        self.batch.record_result(binding['call_id'], category)

    def recover(self, *, simulation_budget=None):
        s = self.session
        with task_lock(s.lock_path):
            budget = self._budget(simulation_budget)
            for wid in s.store.work_ids():
                binding = self._binding(wid)
                if binding is None:
                    continue
                receipt = s.store.work(wid)['receipt']
                if receipt is not None:
                    self._reconcile(binding, receipt, budget, {})
                    continue
                row = next((r for r in self.batch.snapshot()['reservations'] if r['call_id'] == binding['call_id']), None)
                if row is None:
                    raise UnsafeResume('任务绑定的批次预留缺失')
                if row['state'] in {'SEND_INTENT', 'UNKNOWN', 'SETTLED'}:
                    if row['state'] == 'SETTLED' or row['cost'] is not None:
                        raise UnsafeResume('已结算调用缺少可靠回执；保留记录，禁止补造或重发')
                    self.batch.settle(binding['call_id'], None, outcome='UNKNOWN')
                    if not any(r['call_id'] == binding['call_id'] and r['state'] != 'PENDING' for r in self.batch.snapshot()['results']):
                        self.batch.record_result(binding['call_id'], 'UNKNOWN_EFFECT')
                    name = 'V2_LIVE_MODEL' if s.runtime.live_enabled else 'V2_OFFLINE_FIXTURE'
                    s.store.block_uncertain(wid, name, binding['identity']['packet_identity'])
                    raise UnsafeResume('批次发送结果未知；保留两级预留，禁止重发')
                if s.store.action_state('V2_LIVE_MODEL' if s.runtime.live_enabled else 'V2_OFFLINE_FIXTURE', binding['identity']['packet_identity']) in {'RUNNING', 'UNKNOWN'}:
                    raise UnsafeResume('动作journal与发送证据不完整；保守阻断，不自动重发')
            return s._checkpoint()


def record_batch_result(session, work_id, category=None):
    coordinator = getattr(session, 'batch_calls', None)
    if coordinator is not None:
        coordinator.result(work_id, category)
