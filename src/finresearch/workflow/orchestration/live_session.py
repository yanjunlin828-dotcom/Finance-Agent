"""LIVE session and persistent USD accounting sharing the sole research ledger."""
from decimal import Decimal

from finresearch.contracts.live_v2 import LiveCallReceiptV2, LiveRuntimePolicy
from finresearch.contracts.metrics import stable_sha256
from finresearch.model.persistent_budget import PersistentBudgetGuard
from finresearch.storage.session_store import task_lock, UnsafeResume, Cancelled
from finresearch.storage.research_store_v2 import CommitConflict
from finresearch.workflow.orchestration.unified_session import UnifiedSession


class LiveResearchBudget(PersistentBudgetGuard):
    def __init__(self, limits, session):
        self.limits = limits
        config = {'provider':'deepseek','mode':'LIVE','currency':'USD','currency_policy':limits.currency_policy,
                  'currency_limit':None,'maximum_total_calls':limits.maximum_total_model_calls,
                  'model_config':session.runtime.model_config_public.model_dump(mode='json'),
                  'loop_limits':limits.model_dump(mode='json')}
        super().__init__(config,session.directory/'research_budget.sqlite')

    def assert_ready(self):
        from finresearch.contracts.live_v2 import LiveModelConfig
        LiveModelConfig.model_validate(self.config['model_config'])
        if self.config_sha != stable_sha256(self.config) or self.config['mode']!='LIVE':
            raise ValueError('真实预算配置损坏')

    def _reserve(self, probe, estimate, writer=False):
        from finresearch.workflow.orchestration.research_router import ResearchStop
        self.assert_ready()
        if not estimate.is_finite() or estimate<0:
            raise ValueError('真实费用预留必须有限且非负')
        cap = self.limits.maximum_total_model_calls if writer else self.limits.maximum_total_model_calls-1
        if self.total_calls+1>cap:
            raise ResearchStop('MODEL_CALL_LIMIT_WRITER_RESERVED')
        if writer and self.calls_by_probe['live_writer']:
            raise ResearchStop('WRITER_RESERVATION_ALREADY_USED')
        if writer and estimate>self.limits.writer_reserved_cost:
            raise ValueError('作者预留不足以覆盖实际请求包络')
        self.total_calls+=1
        self.calls_by_probe[probe]+=1
        self.reserved_cost+=estimate
        self._pending[self.total_calls]=estimate
        return {'probe_id':probe,'total_calls':self.total_calls,'probe_attempt':self.calls_by_probe[probe],
                'reserved_cost':str(estimate),'currency':'USD'}

    def reserve_call(self, probe_id, estimated_cost):
        if probe_id!='live':
            raise ValueError('真实研究调用身份不匹配')
        return self._transaction(lambda:self._reserve(probe_id,estimated_cost))

    def reserve_writer_call(self, estimated_cost):
        return self._transaction(lambda:self._reserve('live_writer',estimated_cost,True))

    def settle_call(self, reservation, actual_cost):
        def settle():
            if actual_cost is None:
                return  # Unknown supplier usage retains the outstanding reserve.
            if not actual_cost.is_finite() or actual_cost<0:
                raise ValueError('供应商费用估算无效')
            old = self._pending.pop(reservation['total_calls'],None)
            if old is not None:
                self.reserved_cost+=actual_cost-old
        return self._transaction(settle)

    def snapshot(self):
        return self._transaction(lambda:self._payload() | {'mode':'LIVE','currency':'USD',
            'currency_policy':self.limits.currency_policy,'amount_semantics':'ESTIMATED_KNOWN_COST_PLUS_UNKNOWN_RESERVES_NOT_BILL'})

    def _reserve_bound(self, probe_id, estimate, *, writer=False):
        if probe_id != ('live_writer' if writer else 'live'):
            raise ValueError('真实批次调用身份不匹配')
        return self._reserve(probe_id, estimate, writer)


class LiveUnifiedSession(UnifiedSession):
    def __init__(self, directory, source_root, runtime, *, contract_revision=None):
        from finresearch.contracts.execution import capabilities
        if contract_revision is not None:
            capabilities(contract_revision).require('TASK_CREATE', live=True)
        super().__init__(directory,source_root,LiveRuntimePolicy.model_validate(runtime), contract_revision=contract_revision)

    def call_offline_fixture(self,*args,**kwargs):
        raise ValueError('LIVE任务禁止使用回放回执')

    def call_live(self,work_id,client,messages,*,after_receipt=None,after_journal=None,after_reservation=None):
        """Journal once, reserve once, persist public response before acceptance.

        No receipt after an uncertain effect blocks recovery. Known receipt
        adoption never sends HTTP again. A reliable response with unknown usage
        retains its monetary reservation without inventing a zero cost.
        """
        from finresearch.workflow.experiments.experiment_calls import require_batch_attachment
        require_batch_attachment(self, for_execution=True)
        if getattr(self, 'batch_calls', None) is not None:
            return self.batch_calls.call(work_id, client=client, messages=messages,
                after_receipt=after_receipt, after_journal=after_journal, after_reservation=after_reservation)
        with task_lock(self.lock_path):
            identity,_ = self._packet(work_id)
            from finresearch.model.live_v2 import LiveJsonTransport
            if type(client) is not LiveJsonTransport or client.session is not self or client.role != identity.role:
                raise ValueError('真实调用必须绑定同一任务与角色')
            control = self.research_control
            if control is None or not isinstance(control.budget,LiveResearchBudget):
                raise ValueError('真实全任务预算必须先于规划注册')
            self._check_inputs(allow_planning=identity.role=='PLANNER')
            if identity.input_revision != self.store.revision:
                raise CommitConflict('真实调用资料包revision过期')
            from finresearch.model.live_v2 import model_identity
            if identity.model_config_sha256 != stable_sha256(model_identity(self,{})):
                raise UnsafeResume('真实调用配置未绑定资料包身份')
            arguments = identity.model_dump(mode='json')
            name = 'V2_LIVE_MODEL'
            receipt = self.store.work(work_id)['receipt']
            if receipt is not None:
                self.store.adopt_receipt(name,arguments,receipt)
                self._settle_known(receipt,control.budget)
                return receipt
            wire,estimate = client.prepare(identity,messages)
            control.check_time()
            if identity.role=='WRITER':
                from finresearch.storage.article_store_v2 import ArticleStoreV2
                ledger = ArticleStoreV2(self)
                with self.store.transaction() as conn:
                    ledger.check(conn)
            def invoke():
                control.check_time()
                if identity.role=='WRITER':
                    with self.store.transaction() as conn:
                        ledger.check(conn)
                        conn.execute("UPDATE stage_status SET article='RUNNING' WHERE id=1")
                reservation = (control.reserve_writer_call(identity.input_revision,estimate) if identity.role=='WRITER'
                               else control.budget.reserve_call('live',estimate))
                self.store.event({'event':'LIVE_CALL_RESERVED','work_item_id':work_id})
                if after_reservation:
                    after_reservation()
                response,audit,cost = client.send(identity,wire)
                receipt = LiveCallReceiptV2(identity=identity,response=response,reservation=reservation,
                    actual_cost=cost,transport_audit=audit).model_dump(mode='json')
                self.store.record_receipt(work_id,receipt)
                if after_receipt:
                    after_receipt()
                return receipt
            try:
                receipt = self.store.call(name,arguments,invoke,external_model=True,maximum_attempts=1,
                    after_commit=(lambda _:after_journal()) if after_journal else None)
            except Exception as exc:
                from finresearch.workflow.orchestration.research_router import ResearchStop
                if isinstance(exc,ResearchStop):
                    raise
                saved = self.store.work(work_id)['receipt']
                if saved is None:
                    self.store.block_uncertain(work_id,name,arguments)
                else:
                    self._settle_known(saved,control.budget)
                raise
            self._settle_known(receipt,control.budget)
            return receipt

    @staticmethod
    def _settle_known(receipt,budget):
        if receipt['mode']!='LIVE' or not isinstance(budget,LiveResearchBudget):
            raise UnsafeResume('不能混合真实和模拟费用')
        budget.settle_call(receipt['reservation'],Decimal(receipt['actual_cost']) if receipt['actual_cost'] is not None else None)

    def recover(self,**kwargs):
        from finresearch.workflow.experiments.experiment_calls import require_batch_attachment
        require_batch_attachment(self, for_execution=True)
        if getattr(self, 'batch_calls', None) is not None:
            return self.batch_calls.recover(**kwargs)
        if self.research_control is None:
            raise UnsafeResume('先恢复同一真实全任务预算')
        with task_lock(self.lock_path):
            self._check_inputs(allow_planning=self.store.task()['manifest']['spec'] is None)
            for wid in self.store.work_ids():
                identity,_ = self._packet(wid)
                arguments = identity.model_dump(mode='json')
                state = self.store.action_state('V2_LIVE_MODEL',arguments)
                receipt = self.store.work(wid)['receipt']
                if state in {'RUNNING','UNKNOWN'} and receipt is None:
                    self.store.block_uncertain(wid,'V2_LIVE_MODEL',arguments)
                    raise UnsafeResume('真实请求结果未知；保留额度，禁止自动重发')
                if receipt:
                    self.store.adopt_receipt('V2_LIVE_MODEL',arguments,receipt)
                    self._settle_known(receipt,self.research_control.budget)
            return self._checkpoint()
