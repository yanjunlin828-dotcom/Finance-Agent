"""Durable Q2 known-material queue. Shares the six-action/three-batch pool.

No analysis between preparation batches. Each batch uses the existing material
journal/cache, so partial reads resume without charging or reading twice.
"""
import json
from finresearch.contracts.metrics import stable_sha256
from finresearch.storage.research_store_v2 import encoded, CommitConflict
from finresearch.storage.session_store import task_lock, UnsafeResume
from finresearch.workflow.orchestration.research_router import ResearchStop
from finresearch.workflow.orchestration.material_executor import content_fingerprint, source_constraints


def preparation_delivery_id(spec_sha256, requirements_sha256):
    return 'quality-preparation-' + (stable_sha256({'spec': spec_sha256, 'requirements': requirements_sha256})
        if requirements_sha256 is not None else spec_sha256)


class PreparationQueue:
    def __init__(self, executor):
        self.executor, self.session = executor, executor.session
        self.store = self.session.store
        with self.store.transaction() as conn:
            conn.execute('CREATE TABLE IF NOT EXISTS quality_preparation (id INTEGER PRIMARY KEY CHECK(id=1), payload TEXT NOT NULL, digest TEXT NOT NULL)')

    def load(self):
        with self.store.transaction() as conn:
            row = conn.execute('SELECT payload,digest FROM quality_preparation WHERE id=1').fetchone()
        if row is None:
            return None
        value = json.loads(row[0])
        if stable_sha256(value) != row[1]:
            raise UnsafeResume('准备队列摘要损坏')
        return value

    def save(self, value, old):
        with self.store.transaction() as conn:
            self.store._mutable(conn)
            row = conn.execute('SELECT digest FROM quality_preparation WHERE id=1').fetchone()
            if (row[0] if row else None) != (stable_sha256(old) if old else None):
                raise CommitConflict('准备队列CAS冲突')
            conn.execute('INSERT OR REPLACE INTO quality_preparation VALUES(1,?,?)', (encoded(value), stable_sha256(value)))

    def run(self, plan, *, hooks=None):
        control = self.session.research_control
        if control is None:
            raise ValueError('新合同准备前必须绑定全任务时间/模型/成文预算')
        self.executor.sources.validate_session(self.session)
        requirements = self.executor.execution_requirements(plan)
        requirements_sha = requirements.run.digest if requirements is not None else None
        constraints = source_constraints(requirements)
        base_needs, planned_needs = (requirements.execution_needs if requirements is not None
                                     else (plan.needs, plan.planned_needs))
        state = self.load()
        if state is not None and (state['spec_sha256'] != plan.spec.digest
                                  or state.get('requirements_sha256') != requirements_sha):
            raise CommitConflict('准备队列目标变化')
        aggregate_id = preparation_delivery_id(plan.spec.digest, requirements_sha)
        existing = self.store.material_delivery(aggregate_id)
        if existing is not None:
            # Recovery of an existing delivery creates no new read or model
            # call. Do not reserve initial analyses a second time after commit.
            bundle = self.session.codec.bundle.model_validate(existing)
            if constraints:
                self.executor.verify_frozen_sources(plan.spec, bundle, constraints)
            return bundle
        control.check_time()
        budget = control.budget.snapshot()
        registered = set(self.store.work_ids())
        companies = sum(1 for c in {c for item in plan.spec.answer_items for c in item.company_ids}
                        if 'first-analysis-' + c.replace('.', '-') not in registered
                        or self.store.work('first-analysis-' + c.replace('.', '-'))['receipt'] is None)
        if budget['total_calls'] + companies + 1 > control.limits.maximum_total_model_calls:
            raise ResearchStop('MODEL_CALL_LIMIT_WRITER_RESERVED')
        if not self.session.runtime.live_enabled:
            from decimal import Decimal
            if Decimal(budget['reserved_cost']) + companies * control.limits.estimated_cost_per_call + control.limits.writer_reserved_cost > control.limits.simulated_currency_limit:
                raise ResearchStop('COST_LIMIT_WRITER_RESERVED')
        hooks = hooks or {}
        # Coordinator lock is already held by UnifiedResearch.run; direct callers
        # must serialize queue use. Individual reads retain executor.lock.
        if state is None:
            state = {'spec_sha256': plan.spec.digest, 'batch': 0, 'active': None, 'bundles': [],
                     'remaining': [n.model_dump(mode='json') for n in planned_needs],
                     **({'requirements_sha256': requirements_sha} if requirements_sha is not None else {}),
                     **({'completion_needs': [], 'completion_windows': {}} if requirements is not None else {}),
                     'status': {}, 'signatures': []}
            self.save(state, None)
        base = self.executor.execute(plan, **{k: v for k, v in hooks.items() if k in {'after_read', 'after_register'}})
        while True:
            if not state['remaining'] and state['active'] is None:
                from finresearch.workflow.orchestration.context_preparation import completion_requests
                requests = completion_requests(requirements, plan.spec, self.store.current_view(),
                    attempted=(n['local_id'] for n in state.get('completion_needs', ())),
                    attempted_windows=state.get('completion_windows', {}))
                if not requests:
                    break
                old = json.loads(encoded(state))
                additions = [n.model_dump(mode='json') for n, _ in requests]
                state['remaining'] = additions
                state['completion_needs'].extend(additions)
                state['completion_windows'].update({n.local_id: [w.model_dump(mode='json') for w in windows]
                                                    for n, windows in requests})
                self.save(state, old)
            if state['active'] is None:
                try:
                    control.check_time()
                except ResearchStop as exc:
                    old = json.loads(encoded(state))
                    state['status'].update({n['local_id']: str(exc) for n in state['remaining']})
                    state['remaining'] = []
                    self.save(state, old)
                    break
                needs = [self.session.codec.need.model_validate(n) for n in state['remaining']]
                _, groups = self.executor._compile(plan.spec, needs, state.get('completion_windows', {}), constraints=constraints)
                remaining_actions = self.session.runtime.maximum_actions - self.store.material_usage()['incremental']
                # Keep original accepted order. Compiler hashes are never a
                # substitute for user priority. Same executable read is shared.
                order = {n.local_id: i for i, n in enumerate(needs)}
                groups.sort(key=lambda g: min(order[n.local_id] for n in g[1] if n.local_id in order))
                selected, new_sigs = [], []
                for key, grouped, _ in groups:
                    n = grouped[0]
                    deps = (self.executor._inputs(n.company_id, n.calculation_slot, need=n, constraints=constraints)
                            if n.kind == 'CALCULATION' else None)
                    sig = self.executor._signature(key, plan.spec, deps)
                    with self.store.transaction() as conn:
                        used = conn.execute('SELECT 1 FROM material_meter WHERE signature=?', (sig,)).fetchone()
                    capacity = min(remaining_actions, self.session.runtime.maximum_actions_per_batch) if state['batch'] < self.session.runtime.maximum_rounds else 0
                    if used is None and len(new_sigs) >= capacity:
                        continue
                    selected.extend(v for v in grouped if v.local_id in order)
                    if used is None:
                        new_sigs.append(sig)
                if not selected:
                    old = json.loads(encoded(state))
                    reason = 'ADDITIONAL_BATCH_LIMIT' if state['batch'] >= self.session.runtime.maximum_rounds else 'ADDITIONAL_ACTION_LIMIT'
                    state['status'].update({n['local_id']: reason for n in state['remaining']})
                    state['remaining'] = []
                    self.save(state, old)
                    break
                old = json.loads(encoded(state))
                state['batch'] += int(bool(new_sigs))
                state['active'] = {'needs': [n.model_dump(mode='json') for n in selected],
                                   'new_signatures': new_sigs,
                                   'work': 'preparation-materials-' + str(state['batch']) + '-' + stable_sha256([n.local_id for n in selected])[:12]}
                state['signatures'] = list(dict.fromkeys(state['signatures'] + new_sigs))
                self.save(state, old)
                if hooks.get('after_queue_prepare'):
                    hooks['after_queue_prepare']()
            active = state['active']
            bundle = self.executor.execute(plan, needs=active['needs'], phase='INCREMENTAL', batch=state['batch'], round=0,
                work_item_id=active['work'], read_windows={n['local_id']: state['completion_windows'][n['local_id']]
                    for n in active['needs'] if n['local_id'] in state.get('completion_windows', {})},
                **{k: v for k, v in hooks.items() if k in {'after_read', 'after_register'}})
            if hooks.get('after_queue_delivery'):
                hooks['after_queue_delivery']()
            old = json.loads(encoded(state))
            selected_ids = {n['local_id'] for n in active['needs']}
            state['status'].update({n: 'READ_FAILED' if n in bundle.missing_need_ids else 'ACQUIRED_NOT_EVALUATED' for n in selected_ids})
            state['bundles'].append(bundle.model_dump(mode='json'))
            state['remaining'] = [n for n in state['remaining'] if n['local_id'] not in selected_ids]
            state['active'] = None
            self.save(state, old)
        bundles = [base, *(self.session.codec.bundle.model_validate(b) for b in state['bundles'])]
        records = {r.ref.record_id: self.store.current(r.ref.record_id) for b in bundles for r in b.records}
        usage = self.store.material_usage()
        coverage = tuple(type(base.coverage[0]).model_validate(c) for c in self.store.material_coverage().values())
        requested = (*base_needs, *planned_needs,
            *(self.session.codec.need.model_validate(n) for n in state.get('completion_needs', ())))
        aggregate = base.model_copy(update={
            'requested_needs': requested,
            'revision_after': self.store.revision, 'records': tuple(records.values()),
            'actions': tuple(a for b in bundles for a in b.actions), 'results': tuple(r for b in bundles for r in b.results),
            'coverage': coverage, 'missing_need_ids': tuple(dict.fromkeys([*base.missing_need_ids,
                *(n for n, status in state['status'].items() if status != 'ACQUIRED_NOT_EVALUATED')])),
            'delta': base.delta.model_copy(update={'new_refs': tuple(r.ref for r in records.values()),
                'effective_content_sha256': content_fingerprint(self.store.current_view()),
                'affected_companies': plan.spec.scope.companies,
                'affected_need_ids': tuple(n.local_id for n in requested)}),
            'incremental_actions_used': usage['incremental'], 'read_attempts': usage['attempts'],
            'read_utf8_bytes': usage['bytes'], 'preparation_status': state['status']})
        aggregate = self.session.codec.bundle.model_validate(aggregate.model_dump(mode='json'))
        with task_lock(self.session.lock_path):
            self.session._check_inputs()
            self.store.save_material_delivery(aggregate_id, aggregate.model_dump(mode='json'), coverage, read_sizes={}, acquisitions={})
            self.executor._publish_bundle(aggregate_id, aggregate)
        return aggregate
