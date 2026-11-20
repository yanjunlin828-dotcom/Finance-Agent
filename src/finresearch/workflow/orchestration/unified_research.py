"""U3 first pass, U4 bounded research loop and U5 internal article completion.

This consumes U2 plan/material interfaces and the sole U3a assembler. No public
CLI/web default changes. Research readiness is separate from article publication.
"""
from finresearch.contracts.metrics import stable_sha256
from finresearch.storage.research_store_v2 import encoded, remap
from finresearch.storage.session_store import task_lock, UnsafeResume
from finresearch.workflow.orchestration.session_executor import atomic_artifact
from finresearch.workflow.analysis.unified_analysis import UnifiedAnalysis
from finresearch.workflow.orchestration.research_router import ResearchControl, ResearchRouter, ResearchStop
from finresearch.workflow.orchestration.incremental_updates import affected_companies, company_fingerprint
from finresearch.contracts.materials_v2 import MaterialBundle
from finresearch.contracts.loop_v2 import ResearchReply
from finresearch.contracts.research_v2 import MaterialNeed
from finresearch.storage.research_store_v2 import CommitConflict
import json
from decimal import Decimal
from finresearch.model.experiment_budget import BatchLimit


class UnifiedResearch:
    def _writer_resource_stop(self, research):
        coordinator = getattr(self.session, 'batch_calls', None)
        resources = coordinator.writer_resources() if coordinator else None
        if resources is not None and not resources['available']:
            return {'status': 'RESOURCE_STOPPED', 'research': research, 'publication': None,
                'writer_resources': resources, 'semantic_certification': False}

    def complete(self, planner_client, analysis_clients, writer_client, *, loop_limits,
                 research_hooks=None, writer_hooks=None):
        """Internal U4 -> U5 chain; public CLI/service wiring belongs to U6.

        A published task is read without rerunning the stopped coordinator.
        The separate OS coordinator lock covers freeze/write/publish together.
        """
        from finresearch.workflow.writing.final_packets import FinalPacketAssembler
        from finresearch.workflow.writing.article_writer import ArticleWriter
        from finresearch.workflow.writing.article_publication import ArticlePublication
        if self.session.codec.quality:
            from finresearch.workflow.analysis.quality_result import read_result_summary
            final = FinalPacketAssembler(self.session, self.assembler)
            publisher = ArticlePublication(final)
            if final.ledger.get('publication'):
                return publisher.read()
            result = self.run(planner_client, analysis_clients, loop_limits=loop_limits, hooks=research_hooks)
            if result.get('status') not in {'READY_FOR_WRITER', 'LIMITED_READY_FOR_WRITER'}:
                return {'status': result.get('status'), 'research': result, 'publication': None,
                    'result_summary': read_result_summary(self.session.directory, process_ended=True)}
            resource_stop = self._writer_resource_stop(result)
            if resource_stop:
                return resource_stop
            with task_lock(self.session.directory / 'research.lock'):
                prepared = final.prepare()
                outcome = ArticleWriter(final).run(prepared, writer_client, hooks=writer_hooks)
                publication = publisher.publish(prepared, outcome, hooks=writer_hooks)
                if publication:
                    return publication
                return {'status': outcome['status'], 'article_status': outcome['status'], 'research': result,
                    'draft': outcome['draft'].model_dump(mode='json') if outcome.get('draft') else None,
                    'validation': outcome.get('validation'), 'publication': None,
                    'publication_status': 'NOT_PUBLISHED', 'semantic_certification': False,
                    'result_summary': read_result_summary(self.session.directory, process_ended=True),
                    'model_budget': self.session.research_control.budget.snapshot()}
        final = FinalPacketAssembler(self.session,self.assembler)
        publisher = ArticlePublication(final)
        if final.ledger.get('publication'):
            return publisher.read()
        result = self.run(planner_client,analysis_clients,loop_limits=loop_limits,hooks=research_hooks)
        if result.get('status') not in {'READY_FOR_WRITER','LIMITED_READY_FOR_WRITER'}:
            return {'status':result.get('status'),'research':result,'publication':None}
        resource_stop = self._writer_resource_stop(result)
        if resource_stop:
            return resource_stop
        with task_lock(self.session.directory/'research.lock'):
            prepared = final.prepare()
            outcome = ArticleWriter(final).run(prepared,writer_client,hooks=writer_hooks)
            publication = publisher.publish(prepared,outcome,hooks=writer_hooks)
            return publication or {'status':outcome['status'],'research':result,'publication':None}

    def __init__(self, planner, executor, assembler):
        self.session = planner.session
        if executor.session is not self.session or assembler.session is not self.session:
            raise ValueError("首轮组件必须共享任务Session")
        self.planner, self.executor, self.assembler = planner, executor, assembler
        self.analysis = UnifiedAnalysis(self.session, assembler)

    def _publish(self, result):
        atomic_artifact(self.session.directory / "first_pass" / f"{stable_sha256(result)}.json", encoded(result))
        return result

    def first_pass(self, planner_client, analysis_clients, *, analysis_hooks=None):
        """Original request -> frozen goal -> actual material -> analysis -> stop.

        Calls at most one registered analysis per company, never supplements.
        Missing clients preserve ANALYSIS_PENDING; known receipts can recover
        without calling their replay transports. Writer-ready output contains
        full current records, relations, per-requirement evaluations and limits.
        """
        state = self.planner.plan(planner_client)
        if state.phase != "ACCEPTED":
            return {"status": state.phase, "planning": state.model_dump(mode="json")}
        plan = state.accepted
        result_id = "first-pass-" + plan.spec.digest[:32]
        saved = self.session.store.first_pass_result(result_id)
        if saved:
            self.session._check_inputs()
            if saved["research_revision"] != self.session.store.revision:
                raise UnsafeResume("首轮已保存结果不兼容当前revision，交由U4增量协调")
            return self._publish(saved)
        if self.session.codec.quality:
            from finresearch.workflow.orchestration.quality_preparation import PreparationQueue
            bundle = PreparationQueue(self.executor).run(plan)
        else:
            bundle = self.executor.execute(plan)
        results = []
        status = "READY_FOR_WRITER"
        for company in plan.spec.scope.companies:
            if self.session.codec.quality and not any(company in item.company_ids for item in plan.spec.answer_items):
                continue
            work = "first-analysis-" + company.replace(".", "-")
            if work in self.session.store.work_ids():
                prepared = self.assembler.load(work)
            else:
                prepared = self.assembler.prepare(plan, bundle, company, work)
            client = analysis_clients.get(company)
            if prepared.status != "READY":
                status = "CONTEXT_INSUFFICIENT"
                results.append({"company_id": company, "status": status, "measurement": prepared.measurement})
                break
            if client is None:
                status = "ANALYSIS_PENDING"
                results.append({"company_id": company, "status": status})
                break
            outcome = self.analysis.run(prepared, client, **(analysis_hooks or {}).get(company, {}))
            results.append({"company_id": company, "status": outcome.status,
                "work_item_id": prepared.packet.work_item_id, "commit": outcome.commit,
                "response": outcome.response.model_dump(mode="json") if outcome.response else None,
                "accepted_requirements": remap([e.model_dump(mode="json") for e in outcome.response.requirement_evaluations], outcome.commit["assigned_refs"]) if outcome.commit else [],
                "accepted_needs": remap([n.model_dump(mode="json") for n in outcome.response.proposal.needs], outcome.commit["assigned_refs"]) if outcome.commit else [],
                "validation": outcome.report.model_dump(mode="json") if outcome.report else None})
            if outcome.status != "ACCEPTED":
                status = outcome.status
                break
            if outcome.response.proposal.needs:
                status = "NEEDS_SUPPLEMENT"
            elif outcome.response.proposal.stop_reason == "NO_ACTIONABLE_GAP" and status == "READY_FOR_WRITER":
                status = "LIMITED_READY_FOR_WRITER"
        result = {"schema_version": 2, "workflow_version": "UNIFIED_V2", "mode": self.session.runtime.execution_mode,
            "status": status, "spec": plan.spec.model_dump(mode="json"), "research_revision": self.session.store.revision,
            "company_results": results, "records": [r.model_dump(mode="json") for r in self.session.store.current_view()],
            "relations": self.session.store.relations(), "semantic_certification": False,
            "article_status": "NOT_STARTED", "publication_status": "NOT_AVAILABLE", "supplement_actions": 0}
        # Pending remains resumable; invalid outputs are immutable receipts and
        # can be reviewed again, but never automatically repaired/recalled.
        if self.session.codec.quality:
            result['company_results'] = [self._quality_cursor_row(row) for row in result['company_results']]
        if status != "ANALYSIS_PENDING":
            with task_lock(self.session.lock_path):
                self.session._check_inputs()
                self.session.store.save_first_pass_result(result_id, result)
                self.session._checkpoint()
        return self._publish(result)

    def _save_run(self, old, **changes):
        new = json.loads(encoded(old))
        new.update(changes)
        self.session.research_control.cursor.save(new, previous=old)
        return new

    def _quality_cursor_row(self, row):
        return {k: v for k, v in row.items() if k in {'company_id', 'status', 'work_item_id', 'measurement'}} | {
            'accepted_commit_id': row.get('commit', {}).get('operation_id') if row.get('commit') else row.get('accepted_commit_id')}

    def _company_evaluations(self, row, field):
        if not self.session.codec.quality:
            return row.get('accepted_needs' if field == 'needs' else 'accepted_requirements', [])
        commit_id = row.get('accepted_commit_id')
        commit = self.session.store.analysis_result(commit_id) if commit_id else None
        if commit is None:
            return []
        if commit.get('company_id') != row['company_id']:
            raise UnsafeResume('循环游标接受包串公司')
        return commit['evaluations']['proposal']['needs'] if field == 'needs' else commit['evaluations']['requirement_evaluations']

    def _run_result(self, state, status, reason):
        """Read-only projection; program stops retain OPEN gaps, not fake resolutions."""
        revision = self.session.store.revision
        if state["expected_revision"] != revision:
            raise CommitConflict("研究投影revision已变化")
        records = self.session.store.current_view()
        budget = self.session.research_control.budget.snapshot()
        limits = self.session.research_control.limits
        spec = self.session.store.task()["manifest"]["spec"]
        answer_coverage = []
        if spec is not None:
            for company in spec["scope"]["companies"]:
                row = next((r for r in state["company_results"] if r["company_id"] == company),{})
                pending = any(r.lifecycle == "STALE" and getattr(r.payload,"company_id",None) == company for r in records)
                for requirement in spec["answer_requirements"]:
                    if self.session.codec.quality and not any(i['parent_requirement_id'] == requirement['requirement_id'] and company in i['company_ids'] for i in spec['answer_items']):
                        continue
                    evaluation = next((e for e in self._company_evaluations(row, 'requirements') if e["requirement_id"] == requirement["requirement_id"]),None)
                    answer_coverage.append({"company_id":company,"requirement_id":requirement["requirement_id"],
                        "status":"PENDING_RECHECK" if pending else evaluation["status"] if evaluation else "UNEVALUATED",
                        "model_evaluation":evaluation})
        from pydantic import TypeAdapter
        from finresearch.contracts.research_v2 import StopReason
        normalized = {"NO_PROGRESS_LIMIT":"NO_PROGRESS", "MODEL_CALL_LIMIT_WRITER_RESERVED":"ANALYSIS_LIMIT",
            "COST_LIMIT_WRITER_RESERVED":"COST_LIMIT", "ELAPSED_TIME_LIMIT":"TIME_LIMIT",
            "RESEARCH_REVIEW_REQUIRED":"NEEDS_INPUT", "USER_REVIEW_STOP_LIMITED":"NO_ACTIONABLE_GAP",
            "NO_REGISTERED_EXPANSION":"NO_ACTIONABLE_GAP", "NO_ACTIONABLE_REGISTERED_READ":"NO_ACTIONABLE_GAP",
            "SOURCE_REVALIDATION_FAILED":"REQUIRES_NEW_SNAPSHOT", "MATERIAL_VERIFICATION_REJECTED":"REQUIRES_NEW_SNAPSHOT",
            "MISSING_ANALYSIS_TRANSPORT":"NEEDS_INPUT", "BLOCKED":"EXTERNAL_RESULT_UNKNOWN"}.get(reason,reason)
        if reason.startswith('BATCH_'):
            normalized = ('ANALYSIS_LIMIT' if 'CALL' in reason else
                'COST_LIMIT' if any(k in reason for k in ('CURRENCY', 'OVERRUN')) else 'NEEDS_INPUT')
        normalized = TypeAdapter(StopReason).validate_python(normalized)
        result = {"schema_version":2, "workflow_version":"UNIFIED_V2", "mode":self.session.runtime.execution_mode,
            "status":status, "stop_reason":reason, "handoff_stop_reason":normalized, "research_revision":revision,
            "spec":spec, "answer_coverage":answer_coverage,
            "company_results":state["company_results"], "trace":state["trace"],
            "records":[r.model_dump(mode="json") for r in records], "relations":self.session.store.relations(),
            "valid_records":[r.model_dump(mode="json") for r in records if r.lifecycle == "CURRENT"],
            "waiting": {"expected_state_sha256":stable_sha256(state),"request":state.get("waiting")} if status == "WAITING_INPUT" else None,
            "unresolved_gaps":[r.model_dump(mode="json") for r in records if r.payload.kind == "GAP" and r.payload.status in {"OPEN","WAITING"} and r.lifecycle == "CURRENT"],
            "pending_card_refs":[r.ref.model_dump(mode="json") for r in records if r.lifecycle == "STALE"],
            "material_coverage":list(self.session.store.material_coverage().values()),
            "research_answers":state.get("answers",[]),
            "material_usage":self.session.store.material_usage(), "model_budget":budget,
            "writer_budget_available":budget["total_calls"] < limits.maximum_total_model_calls and (self.session.runtime.live_enabled or Decimal(budget["reserved_cost"]) + limits.writer_reserved_cost <= limits.simulated_currency_limit),
            "writer_reserved_calls":1, "writer_reserved_cost":str(self.session.research_control.limits.writer_reserved_cost),
            "rounds":state["round"], "batches":state["batch"], "no_progress_batches":state["no_progress_batches"],
            "semantic_certification":False, "article_status":"NOT_STARTED", "publication_status":"NOT_AVAILABLE"}
        if revision != self.session.store.revision:
            raise CommitConflict("构造研究投影期间revision变化")
        coordinator = getattr(self.session, 'batch_calls', None)
        resources = coordinator.writer_resources() if coordinator else None
        if resources is not None:
            result['writer_resources'] = resources
            result['writer_budget_available'] = result['writer_budget_available'] and resources['available']
        if self.session.codec.quality and spec is not None:
            from finresearch.workflow.projection.quality_projection import answer_projection
            typed_spec = self.session.codec.spec.model_validate(spec)
            result['answer_items'] = []
            result['mandatory_qualifiers'] = []
            for company in typed_spec.scope.companies:
                commit = self.session.store.latest_quality_commit(company)
                result['answer_items'].extend(r for r in answer_projection(typed_spec, commit, records) if r['company_id'] == company)
                if commit:
                    result['mandatory_qualifiers'].extend(commit['qualifiers'])
            result['contract_revision'] = self.session.codec.revision
            result['article_status'] = 'NOT_STARTED'
            parents = {i.item_id: i.parent_requirement_id for i in typed_spec.answer_items}
            for row in result['answer_coverage']:
                if any(i['company_id'] == row['company_id'] and parents[i['item_id']] == row['requirement_id']
                       and i['status'] in {'PENDING_RECHECK', 'UNEVALUATED'} for i in result['answer_items']):
                    row['status'] = 'PENDING_RECHECK'
            from finresearch.workflow.orchestration.quality_preparation import PreparationQueue
            prep = PreparationQueue(self.executor).load() or {}
            result['remaining_budget'] = {'additional_actions': max(0, self.session.runtime.maximum_actions - result['material_usage']['incremental']),
                'additional_batches': max(0, self.session.runtime.maximum_rounds - state['batch']),
                'analysis_calls_after_writer_reserve': max(0, limits.maximum_total_model_calls - budget['total_calls'] - 1)}
            result['stop_category'] = ('MODEL_STOP_WITH_LIMITATIONS' if reason == 'NO_ACTIONABLE_GAP' else
                'ANSWERED' if reason == 'ANSWER_REQUIREMENTS_MET' else 'BOUNDARY_STOP')
            result['stop_detail'] = {'reason': reason,
                'explanation': '当前分析未提出进一步合法动作；不表示所有查询已穷尽' if reason == 'NO_ACTIONABLE_GAP' else '按登记能力、资源或回答条件停止',
                'unexecuted_preparation': {k: v for k, v in prep.get('status', {}).items() if v != 'ACQUIRED_NOT_EVALUATED'},
                'remaining_proposed_needs': [n for row in state['company_results'] for n in self._company_evaluations(row, 'needs')],
                'deferred_or_rejected': [t['request'] for t in state['trace']],
                'pending_items': [{'company_id': i['company_id'], 'item_id': i['item_id']} for i in result['answer_items'] if i['status'] in {'PENDING_RECHECK', 'UNEVALUATED'}]}
            # C4's finite resource stop is not a valid old writer handoff when
            # a registered new source has not yet been accepted by analysis.
            if status in {'READY_FOR_WRITER', 'LIMITED_READY_FOR_WRITER'} and any(
                    row.get('accepted_commit_id') and self.session.store.analysis_result(row['accepted_commit_id'])[
                        'accepted_analysis'].get('contract_revision') == 'context_analysis_1'
                    for row in state['company_results']) and (
                    result['pending_card_refs'] or result['stop_detail']['pending_items']):
                result['status'] = 'RESEARCH_PENDING'
                result['writer_blockers'] = ['UNANALYSED_MATERIAL_OR_PENDING_RECHECK']
        return result

    def _prepare_stop_result(self, state, result):
        """Default identity hook; context profiles may check writer feasibility."""
        return result

    def _finish_run(self, state, status, reason):
        control = self.session.research_control
        if state["phase"] == "FIRST_PASS":
            revision = control.cursor.check_initial_revision(state)
        elif state["phase"] == "READ":
            revision = control.cursor.check_read_revision(state)
        else:
            revision = state["expected_revision"]
            if revision != self.session.store.revision:
                raise CommitConflict("研究停止前revision变化")
        state = self._save_run(state,expected_revision=revision)
        if state["active"] is not None:
            # An interrupted read may have durably added material before its
            # delivery/cursor. Keep affected old judgments out of writer heads.
            pending = [c for c in state["fingerprints"] if company_fingerprint(self.session.store,c) != state["fingerprints"][c]]
            for company in pending:
                if company not in state["active"]["invalidated"]:
                    state = self.session.research_control.cursor.invalidate(state,company)
        if self.session.store.task()["manifest"]["spec"] is None and status == "LIMITED_READY_FOR_WRITER":
            status = "RESEARCH_PENDING"
        result = self._run_result(state,status,reason)
        result = self._prepare_stop_result(state, result)
        coordinator = getattr(self.session, 'batch_calls', None)
        if coordinator and result['status'] not in {'READY_FOR_WRITER', 'LIMITED_READY_FOR_WRITER'}:
            coordinator.close_writer_hold(result['stop_reason'])
            resources = coordinator.writer_resources()
            if resources is not None:
                result['writer_resources'] = resources
                result['writer_budget_available'] = False
        state = self._save_run(state,phase="STOPPED",result=result,expected_revision=result["research_revision"])
        self.session._checkpoint()
        atomic_artifact(self.session.directory / "research_result.json",encoded(result))
        return result

    def run(self, planner_client, analysis_clients, *, loop_limits, analysis_hooks=None,
            supplement_hooks=None, hooks=None):
        """Original request -> U2/U3 -> bounded U4 updates -> writer handoff.

        Uses locked local sources/replay transports only. Persist the active
        read batch before execution and each company's work identity before
        calling. Recovery replays known deliveries/commits, never unknown calls.
        No article or publication is created. Hooks are trusted fault fixtures.
        """
        hooks = hooks or {}
        def hook(name):
            if name in hooks:
                hooks[name]()
        with task_lock(self.session.directory / "research.lock"):
            # Coordinator lock is distinct: existing node locks are not reentrant.
            # Waiting can be inspected; other source/cancel/terminal checks remain.
            self.session._check_inputs(allow_planning=True)
            control = ResearchControl(self.session,loop_limits)
            self.session.research_control = control
            router = ResearchRouter(self.executor)
            state = control.cursor.load()
            if state["phase"] != "WAITING_INPUT":
                self.session.recover()  # Settle reliable receipts before revision/CAS rejection, without resending.
            if state["phase"] == "STOPPED":
                if state["expected_revision"] != self.session.store.revision:
                    raise CommitConflict("研究停止结果已过期")
                self.session._checkpoint()
                atomic_artifact(self.session.directory / "research_result.json",encoded(state["result"]))
                return state["result"]
            if state["phase"] == "WAITING_INPUT":
                return self._run_result(state,"WAITING_INPUT","RESEARCH_REVIEW_REQUIRED")
            try:
                while True:
                    if state["phase"] == "FIRST_PASS":
                        first = self.first_pass(planner_client,analysis_clients,analysis_hooks=analysis_hooks)
                        if "company_results" not in first:
                            # PRE/POST planning waits remain owned by U2's reply contract.
                            return first
                        control.cursor.check_initial_revision(state)
                        state = self._save_run(state,company_results=first["company_results"],
                            expected_revision=first["research_revision"],
                            fingerprints={c:company_fingerprint(self.session.store,c) for c in self.planner.session.store.planning().accepted.spec.scope.companies})
                        if self.session.codec.quality:
                            from finresearch.workflow.orchestration.quality_preparation import PreparationQueue
                            prep = PreparationQueue(self.executor).load()
                            state = self._save_run(state, batch=prep['batch'])
                            plan = self.session.store.planning().accepted
                            commits = {c: self.session.store.latest_quality_commit(c) for c in plan.spec.scope.companies}
                            state = self._save_run(state, fingerprints={c: v['evaluated_material_sha256'] for c, v in commits.items() if v})
                        if first["status"] not in {"NEEDS_SUPPLEMENT","READY_FOR_WRITER","LIMITED_READY_FOR_WRITER"}:
                            if first["status"] == "ANALYSIS_PENDING":
                                return first
                            return self._finish_run(state,first["status"],first["status"])
                        state = self._save_run(state,phase="ROUTE")
                    plan = self.session.store.planning().accepted
                    if state["phase"] == "ROUTE":
                        if state["expected_revision"] != self.session.store.revision:
                            raise CommitConflict("路由前research revision已变化，禁止隐式合并")
                        if state.get("requested_stop"):
                            return self._finish_run(state,"LIMITED_READY_FOR_WRITER",state["requested_stop"])
                        needs = [n for row in state["company_results"] for n in self._company_evaluations(row, 'needs')
                                 if n['local_id'] not in state.get('suppressed_control_need_ids', [])]
                        if not needs:
                            limited = any(e["status"] != "MET" for row in state["company_results"] for e in self._company_evaluations(row, 'requirements'))
                            return self._finish_run(state,"LIMITED_READY_FOR_WRITER" if limited else "READY_FOR_WRITER",
                                "NO_ACTIONABLE_GAP" if limited else "ANSWER_REQUIREMENTS_MET")
                        control.check_time()
                        coordinator = getattr(self.session, 'batch_calls', None)
                        if coordinator:
                            coordinator.check_research_capacity()
                        if state["no_progress_batches"] >= self.session.runtime.maximum_no_progress_batches:
                            return self._finish_run(state,"LIMITED_READY_FOR_WRITER","NO_PROGRESS_LIMIT")
                        if state["round"] >= self.session.runtime.maximum_rounds:
                            return self._finish_run(state,"LIMITED_READY_FOR_WRITER","ROUND_LIMIT")
                        if self.session.codec.quality and state['batch'] >= self.session.runtime.maximum_rounds:
                            return self._finish_run(state, 'LIMITED_READY_FOR_WRITER', 'ROUND_LIMIT')
                        request = router.compile(plan,needs,state["attempted"])
                        if request["status"] == "WAITING_INPUT":
                            state = self._save_run(state,phase="WAITING_INPUT",waiting=request)
                            hook("after_waiting_state")
                            return self._run_result(state,"WAITING_INPUT",request["reason"])
                        if request["status"] != "READY":
                            return self._finish_run(state,"LIMITED_READY_FOR_WRITER",request["reason"])
                        # Do not consume reads if no possible re-analysis budget remains.
                        budget = control.budget.snapshot()
                        if budget["total_calls"] >= control.limits.maximum_total_model_calls - 1:
                            raise ResearchStop("MODEL_CALL_LIMIT_WRITER_RESERVED")
                        if not self.session.runtime.live_enabled and Decimal(budget["reserved_cost"]) + control.limits.estimated_cost_per_call + control.limits.writer_reserved_cost > control.limits.simulated_currency_limit:
                            raise ResearchStop("COST_LIMIT_WRITER_RESERVED")
                        batch, round_ = state["batch"]+1,state["round"]+1
                        active = {"request":request,"work_id":f"supplement-materials-{batch}","bundle":None,
                            "companies":[],"company_index":0,"invalidated":[],"work_ids":{},"accepted":[],"material_revision_before":self.session.store.revision}
                        state = self._save_run(state,phase="READ",round=round_,batch=batch,active=active)
                        hook("after_batch_prepare")
                    if state["phase"] == "READ":
                        control.cursor.check_read_revision(state)
                        active = json.loads(encoded(state["active"]))
                        bundle = self.executor.execute(plan,needs=tuple(self.session.codec.need.model_validate(n) for n in active["request"]["needs"]),
                            phase="INCREMENTAL",batch=state["batch"],round=state["round"],work_item_id=active["work_id"],
                            read_windows=active["request"]["read_windows"],
                            **{k:hooks[k] for k in ("after_read","after_register") if k in hooks})
                        hook("after_materials")
                        revision = control.cursor.check_read_revision(state)
                        if any(r.status == "REQUIRES_NEW_SNAPSHOT" for r in bundle.results):
                            return self._finish_run(state,"REQUIRES_NEW_SNAPSHOT","SOURCE_REVALIDATION_FAILED")
                        active["bundle"] = bundle.model_dump(mode="json")
                        active["companies"] = list(affected_companies(self.session.store,bundle,state["fingerprints"]))
                        if self.session.codec.quality:
                            active['prior_commit_ids'] = {c: self.session.store.latest_quality_commit(c)['result']['operation_id']
                                for c in active['companies'] if self.session.store.latest_quality_commit(c)}
                        if not active["companies"]:
                            trace = state["trace"] + [{"batch":state["batch"],"round":state["round"],"request":active["request"],
                                "results":[r.model_dump(mode="json") for r in bundle.results],"effective_content_changed":False,"analysis_work_ids":[]}]
                            state = self._save_run(state,phase="ROUTE",active=None,trace=trace,
                                no_progress_batches=state["no_progress_batches"]+1,
                                attempted=list(dict.fromkeys(state["attempted"]+active["request"]["new_signatures"])),
                                expected_revision=revision)
                            continue
                        state = self._save_run(state,phase="UPDATE",active=active,expected_revision=revision)
                    if state["phase"] == "UPDATE":
                        active = state["active"]
                        bundle = self.session.codec.bundle.model_validate(active["bundle"])
                        while active["company_index"] < len(active["companies"]):
                            company = active["companies"][active["company_index"]]
                            if company not in active["invalidated"]:
                                state = control.cursor.invalidate(state,company)
                                active = state["active"]
                                self.session._checkpoint()
                                hook("after_invalidation")
                            work = active["work_ids"].get(company,f"supplement-analysis-{state['batch']}-{company.replace('.','-')}")
                            committed, expected = None, state["expected_revision"]
                            if work in self.session.store.work_ids():
                                prepared = self.assembler.prepare_incremental(plan, bundle, company, work,
                                    previous_commit_id=active.get('prior_commit_ids', {}).get(company))
                                committed = self.session.store.analysis_result(prepared.operation_id)
                                expected = committed["result"]["revision"] if committed else state["expected_revision"]
                                if self.session.store.revision != expected:
                                    raise CommitConflict("增量分析前/恢复时revision变化")
                            else:
                                if self.session.store.revision != state["expected_revision"]:
                                    raise CommitConflict("增量组包前revision变化")
                                prepared = self.assembler.prepare_incremental(plan, bundle, company, work,
                                    previous_commit_id=active.get('prior_commit_ids', {}).get(company))
                            if prepared.status == "READY" and committed is None and prepared.identity.input_revision != expected:
                                raise CommitConflict("增量组包期间revision变化")
                            updated = json.loads(encoded(active)); updated["work_ids"][company] = work
                            state = self._save_run(state,active=updated,expected_revision=expected)
                            active = state["active"]
                            hook("after_packet")
                            if prepared.status != "READY":
                                return self._finish_run(state,"CONTEXT_INSUFFICIENT","CONTEXT_INSUFFICIENT")
                            client = analysis_clients.get(company)
                            if client is None:
                                return self._run_result(state,"ANALYSIS_PENDING","MISSING_ANALYSIS_TRANSPORT")
                            outcome = self.analysis.run(prepared,client,**(supplement_hooks or {}).get(company,{}))
                            hook("after_analysis")
                            if outcome.status != "ACCEPTED":
                                return self._finish_run(state,outcome.status,outcome.status)
                            if self.session.store.revision != outcome.commit["revision"]:
                                raise CommitConflict("接纳分析后revision已变化")
                            row = {"company_id":company,"status":outcome.status,"work_item_id":prepared.packet.work_item_id,"commit":outcome.commit,
                                "response":outcome.response.model_dump(mode="json"),
                                "accepted_requirements":remap([e.model_dump(mode="json") for e in outcome.response.requirement_evaluations],outcome.commit["assigned_refs"]),
                                "accepted_needs":remap([n.model_dump(mode="json") for n in outcome.response.proposal.needs],outcome.commit["assigned_refs"]),
                                "validation":outcome.report.model_dump(mode="json")}
                            if self.session.codec.quality:
                                row = self._quality_cursor_row(row)
                            updated = json.loads(encoded(active)); updated["accepted"].append(row); updated["company_index"] += 1
                            companies = [row if r["company_id"] == company else r for r in state["company_results"]]
                            analyzed_sha = (self.session.store.analysis_result(outcome.commit['operation_id'])['evaluated_material_sha256']
                                if self.session.codec.quality else company_fingerprint(self.session.store, company))
                            fingerprints = state["fingerprints"] | {company: analyzed_sha}
                            state = self._save_run(state,active=updated,company_results=companies,fingerprints=fingerprints,expected_revision=outcome.commit["revision"])
                            active = state["active"]
                            hook("after_analysis_state")
                        trace = state["trace"] + [{"batch":state["batch"],"round":state["round"],"request":active["request"],
                            "results":[r.model_dump(mode="json") for r in bundle.results],"effective_content_changed":True,
                            "analysis_work_ids":list(active["work_ids"].values()),"commits":[r.get('accepted_commit_id') if self.session.codec.quality else r["commit"] for r in active["accepted"]]}]
                        no_progress = 0
                        if self.session.codec.quality:
                            from finresearch.workflow.analysis.quality_normalization import structural_progress
                            progress = [structural_progress(self.session.store.analysis_result(r['accepted_commit_id']),
                                self.session.store.analysis_result(active.get('prior_commit_ids', {}).get(r['company_id']))
                                if active.get('prior_commit_ids', {}).get(r['company_id']) else None) for r in active['accepted']]
                            trace[-1]['content_progress'] = progress
                            no_progress = state['no_progress_batches'] + 1 if not any(p['has_structural_progress'] for p in progress) else 0
                        state = self._save_run(state,phase="ROUTE",active=None,trace=trace,no_progress_batches=no_progress,
                            attempted=list(dict.fromkeys(state["attempted"]+active["request"]["new_signatures"])),expected_revision=state["expected_revision"])
                        self.session._checkpoint()
                        hook("after_batch_state")
            except BatchLimit as exc:
                # A known refusal before send is a resource boundary. Never
                # relabel an already-uncertain effect as an innocuous stop.
                if self.session.store.task()['status'] == 'BLOCKED':
                    raise UnsafeResume('批次限制发生在结果未知的动作后；禁止自动恢复') from exc
                current = control.cursor.load()
                resources = getattr(self.session, 'batch_calls').writer_resources()
                ready = (current['phase'] == 'ROUTE' and resources and resources['available']
                    and not any(r.lifecycle == 'STALE' for r in self.session.store.current_view()))
                return self._finish_run(current,
                    'LIMITED_READY_FOR_WRITER' if ready else 'RESOURCE_STOPPED', str(exc))
            except ResearchStop as exc:
                # Reload in case an atomic invalidation/cursor transaction advanced.
                return self._finish_run(control.cursor.load(),"LIMITED_READY_FOR_WRITER",str(exc))
            except CommitConflict:
                raise  # CAS conflicts never masquerade as a tool/source outcome.
            except ValueError:
                current = control.cursor.load()
                if current["phase"] != "READ":
                    raise
                return self._finish_run(current,"REQUIRES_NEW_SNAPSHOT","MATERIAL_VERIFICATION_REJECTED")

    def reply(self, reply):
        """Version-bound review acknowledgment; never change goal/source or add facts.

        Human answers are audit context, not verified evidence. Public UI wiring
        belongs to U6. Continuing can only consume existing registered read needs.
        """
        reply = ResearchReply.model_validate(reply)
        control = self.session.research_control
        if control is None:
            raise ValueError("须先恢复同一loop_limits")
        data = reply.model_dump(mode="json"); digest = stable_sha256(data)
        with task_lock(self.session.lock_path):
            self.session._check_inputs(allow_planning=True)
            plan = self.session.store.planning().accepted
            with self.session.store.transaction() as conn:
                stored = conn.execute("SELECT digest,payload FROM research_run WHERE id=1").fetchone()
                state = json.loads(stored[1])
                if stable_sha256(state) != stored[0]:
                    raise UnsafeResume("研究回答游标损坏")
                row = conn.execute("SELECT digest FROM research_reply WHERE id=?",(reply.reply_id,)).fetchone()
                if row:
                    if row[0] != digest:
                        raise CommitConflict("重复回答ID内容冲突")
                    return state
                self.session.store._mutable(conn,allow_draft=True)
                if state["phase"] != "WAITING_INPUT" or stable_sha256(state) != reply.expected_state_sha256 or reply.expected_revision != self.session.store._revision(conn) or reply.scope != plan.spec.scope:
                    raise CommitConflict("研究回答状态/revision/范围已过期或改变")
                new = json.loads(encoded(state)); new["answers"] = new.get("answers",[]) + list(reply.answers)
                for row in new["company_results"]:
                    if self.session.codec.quality:
                        new.setdefault('suppressed_control_need_ids', []).extend(n['local_id'] for n in self._company_evaluations(row, 'needs') if n['kind'] in {'CLARIFICATION','HUMAN_REVIEW'})
                    else:
                        row["accepted_needs"] = [n for n in row["accepted_needs"] if n["kind"] not in {"CLARIFICATION","HUMAN_REVIEW"}]
                new["phase"] = "ROUTE"
                if reply.disposition == "STOP_LIMITED":
                    new["requested_stop"] = "USER_REVIEW_STOP_LIMITED"
                conn.execute("INSERT INTO research_reply VALUES(?,?)",(reply.reply_id,digest))
                conn.execute("UPDATE research_run SET digest=?,payload=? WHERE id=1",(stable_sha256(new),encoded(new)))
                conn.execute("UPDATE task SET status='RUNNING' WHERE id=1")
                conn.execute("UPDATE stage_status SET research='RUNNING' WHERE id=1")
                self.session.store._emit(conn,{"event":"RESEARCH_REPLY_ACCEPTED","revision":self.session.store._revision(conn),"reason":"确认原范围；回答不作为已核验财务事实"})
            return new
