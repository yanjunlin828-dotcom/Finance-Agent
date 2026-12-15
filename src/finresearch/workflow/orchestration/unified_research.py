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


def unavailable_items(spec, rows):
    """Keep program-confirmed empty branches separate from model evaluations."""
    return [dict(company_id=row['company_id'], item_id=item.item_id, question=item.question,
                 material_limits=row['measurement']['material_limits'])
            for row in rows if row['status'] == 'CONTEXT_INSUFFICIENT'
            and row.get('measurement', {}).get('absent_material_sha256')
            for item in spec.answer_items if row['company_id'] in item.company_ids]


def sample_coverage(spec, evaluations):
    """Count only actual adopted findings for each shared question, including limited ones."""
    used = {(row['item_id'], row['company_id']) for row in evaluations
            if row['status'] in ('ANSWERED', 'LIMITED')
            and (row.get('model_evaluation') or {}).get('finding_refs')}
    coverage = []
    for item in spec.answer_items:
        if len(item.company_ids) < 2:
            continue
        covered = sorted(c for c in item.company_ids if (item.item_id, c) in used)
        missing = sorted(set(item.company_ids) - set(covered))
        detail = f'有可用证据的公司为 {len(covered)} / {len(item.company_ids)} 家。'
        if missing:
            detail += '缺少可用证据的公司包括' + '、'.join(missing) + '，涉及这些公司的比较暂无法确认。'
        coverage.append(dict(item_id=item.item_id, with_evidence=covered, without_evidence=missing, detail=detail))
    return coverage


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

    def _analysis_client(self, clients, company, prepared):
        select = getattr(clients, 'get_prepared', None)
        if select is None:
            return clients.get(company)
        return select(company, prepared, session=self.session)

    def _resume_company(self, row):
        """A local read may advance the global revision without changing this company."""
        company = row['company_id']
        store = self.session.store
        commit = store.latest_quality_commit(company)
        if row['status'] == 'ACCEPTED':
            if (not commit or commit['result']['operation_id'] != row['accepted_commit_id']
                    or commit['company_id'] != company):
                raise UnsafeResume('Prior company analysis no longer owns this work')
            expected = commit['evaluated_material_sha256']
        elif row['status'] == 'CONTEXT_INSUFFICIENT' and not commit:
            expected = row['measurement'].get('absent_material_sha256')
        else:
            raise UnsafeResume('Unfinished company cannot be skipped after a local read')
        if not expected or company_fingerprint(store, company) != expected:
            raise UnsafeResume('Prior company materials changed during a local follow-up')

    def first_pass(self, planner_client, analysis_clients, *, analysis_hooks=None, resumed=()):
        """Original request -> frozen goal -> actual material -> analysis -> stop.

        Visit the company's actual dependencies and yield registered gaps to the loop.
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
            if self.executor.sources.inputs.public_filing_policy is not None:
                from finresearch.workflow.orchestration.public_filings import PublicFilingPreparation
                snapshot = self.executor.execution_requirements(plan)
                missing = PublicFilingPreparation(self.session, self.executor.sources).missing_reviewed_needs(
                    snapshot, allow_partial=self.planner.allow_local_item_limits)
                if missing:
                    return {"status": "REQUIRED_PUBLIC_FILING_UNAVAILABLE", "need_ids": list(missing)}
        else:
            bundle = self.executor.execute(plan)
        from finresearch.workflow.orchestration.node_analysis import NodeGapPending, final_open_gap
        prior = {r['company_id']: r for r in resumed}
        results = []
        status = "READY_FOR_WRITER"
        for company in plan.spec.scope.companies:
            if self.session.codec.quality and not any(company in item.company_ids for item in plan.spec.answer_items):
                continue
            if company in prior:
                row = prior[company]
                self._resume_company(row)
                results.append(row)
                if self._company_evaluations(row, 'needs'):
                    status = 'NEEDS_SUPPLEMENT'
                elif status == 'READY_FOR_WRITER' and (row['status'] != 'ACCEPTED' or any(
                        e['status'] != 'MET' for e in self._company_evaluations(row, 'requirements'))):
                    status = 'LIMITED_READY_FOR_WRITER'
                continue
            work = "first-analysis-" + company.replace(".", "-")
            while True:
                if work in self.session.store.work_ids():
                    prepared = self.assembler.load(work)
                else:
                    try:
                        prepared = self.assembler.prepare(plan, bundle, company, work)
                    except NodeGapPending as pending:
                        pending.completed = [self._quality_cursor_row(r) for r in results]
                        raise
                client = self._analysis_client(analysis_clients, company, prepared) if prepared.status == "READY" else None
                if prepared.status != "READY" or client is None:
                    break
                outcome = self.analysis.run(prepared, client, **(analysis_hooks or {}).get(company, {}))
                if outcome.status == "NODE_COMPANY_COMMIT_REQUIRED":
                    owner = final_open_gap(self.session.store, prepared)
                    if owner is not None:
                        raise NodeGapPending(owner, completed=[self._quality_cursor_row(r) for r in results])
                if outcome.status != "NODE_ADOPTED":
                    break
            if prepared.status != "READY":
                results.append({"company_id": company, "status": "CONTEXT_INSUFFICIENT", "measurement": prepared.measurement})
                if prepared.measurement.get("absent_material_sha256"):
                    if status == "READY_FOR_WRITER":
                        status = "LIMITED_READY_FOR_WRITER"
                    continue
                status = "CONTEXT_INSUFFICIENT"
                if prepared.measurement.get("material_limits"):
                    continue
                break
            if client is None:
                status = "ANALYSIS_PENDING"
                results.append({"company_id": company, "status": status})
                break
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
        if status in {"NEEDS_SUPPLEMENT", "READY_FOR_WRITER", "LIMITED_READY_FOR_WRITER"} and (
                not any(row['status'] == 'ACCEPTED' for row in results)
                or any(row['status'] == 'CONTEXT_INSUFFICIENT' and not row['measurement'].get('absent_material_sha256')
                       for row in results)):
            status = "CONTEXT_INSUFFICIENT"
        result = {"schema_version": 2, "workflow_version": "UNIFIED_V2", "mode": self.session.runtime.execution_mode,
            "status": status, "spec": plan.spec.model_dump(mode="json"), "research_revision": self.session.store.revision,
            "company_results": results, "records": [r.model_dump(mode="json") for r in self.session.store.current_view()],
            "relations": self.session.store.relations(), "semantic_certification": False,
            "article_status": "NOT_STARTED", "publication_status": "NOT_AVAILABLE", "supplement_actions": 0}
        # Pending remains resumable; invalid outputs are immutable receipts and
        # can be reviewed again, but never automatically repaired/recalled.
        if self.session.codec.quality:
            result['company_results'] = [self._quality_cursor_row(row) for row in result['company_results']]
        if status not in {"ANALYSIS_PENDING", "NODE_COMPANY_COMMIT_REQUIRED"}:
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

    def _update_open_leaf(self, state, plan, clients, hooks):
        from finresearch.workflow.orchestration.node_analysis import LocalGapUnavailable, verify_gap_owner
        from finresearch.workflow.orchestration.node_analysis import persisted_node_adoption
        owner, active = state['node_gap'], state['active']
        company = owner['company_id']
        store = self.session.store
        pinned = active['work_ids'].get(company)
        saved_route = False
        try:
            if pinned:
                prepared = self.assembler.load(pinned)
                committed = store.analysis_result(prepared.operation_id)
                expected = committed['result']['revision'] if committed else state['expected_revision']
                ws = prepared.packet.planning_leaf_workset
                if (store.revision != expected or prepared.identity.input_revision != state['expected_revision']
                        or prepared.identity.company_id != company or ws['node_read']['proof'] != owner['proof']
                        or 'other_item_roots' not in ws['node_scope']):
                    raise UnsafeResume('Saved company work does not own this node update')
            else:
                if store.revision != state['expected_revision'] or verify_gap_owner(self.assembler, owner) != owner['document_id']:
                    raise UnsafeResume('Node update has an unexpected owner or revision')
                bundle = self.session.codec.bundle.model_validate(active['bundle'])
                prepared = self.assembler.prepare_context(plan, bundle, company, active['work_id']+'-analysis',
                    self.assembler.registries[company], message_format=self.assembler.message_format,
                    analysis_ingress=self.assembler.analysis_ingress, node_update=owner)
                if prepared.status == 'READY' and 'other_item_roots' in prepared.packet.planning_leaf_workset['node_scope']:
                    active = {**active, 'work_ids': {**active['work_ids'], company: prepared.identity.work_item_id}}
                    state = self._save_run(state, active=active)
                    saved_route = True
        except LocalGapUnavailable as exc:
            state = self._save_run(state, node_gap_stop=str(exc))
            return self._finish_run(state, 'NODE_GAP_UNRESOLVED', 'NO_ACTIONABLE_REGISTERED_READ')
        if prepared.status != 'READY':
            return self._finish_run(state, 'CONTEXT_INSUFFICIENT', 'CONTEXT_INSUFFICIENT')
        client = self._analysis_client(clients, company, None if saved_route else prepared)
        if client is None:
            return self._run_result(state, 'ANALYSIS_PENDING', 'MISSING_ANALYSIS_TRANSPORT')
        outcome = self.analysis.run(prepared, client, **hooks.get(company, {}))
        if outcome.status == 'ACCEPTED':
            focus = prepared.packet.planning_leaf_workset['node_scope']
            commit = store.analysis_result(prepared.operation_id)
            if (not commit or commit['result'] != outcome.commit or store.revision != outcome.commit['revision']
                    or 'other_item_roots' not in focus or commit['accepted_analysis']['identity'] != prepared.identity.model_dump(mode='json')):
                raise UnsafeResume('Company resolution requires the current committed root')
            from finresearch.workflow.analysis.context_analysis import node_adoption_artifact
            root = node_adoption_artifact(prepared.identity, prepared.context, store.work(prepared.identity.work_item_id)['receipt'])
            digest = stable_sha256(root)
            if json.loads((self.session.directory / 'analysis_validation' / (digest + '.json')).read_bytes()) != root:
                raise UnsafeResume('Committed root adoption proof differs from the node trace')
            read = prepared.packet.planning_leaf_workset['node_read']
            trace = dict(batch=state['batch'], round=state['round'], request=active['request'], results=active['bundle']['results'],
                effective_content_changed=not read.get('no_new_evidence'), node_gap_proof=owner['proof'], parent_proof=digest,
                direct_child_proofs=focus['child_adoptions'], other_item_roots=focus['other_item_roots'],
                analysis_work_ids=[prepared.identity.work_item_id], commits=[prepared.operation_id])
            row = dict(company_id=company, status='ACCEPTED', work_item_id=prepared.identity.work_item_id, accepted_commit_id=prepared.operation_id)
            prior = [r for r in state['company_results'] if r['company_id'] != company]
            # Return to the interrupted first pass so later companies get their own
            # turn. Reuse earlier accepted work only against its current fingerprint.
            resume = 'FIRST_PASS' if len(plan.spec.scope.companies) > 1 else 'ROUTE'
            self._save_run(state, phase=resume, active=None, node_gap=None, trace=[*state['trace'], trace],
                company_results=[*prior, row], expected_revision=store.revision,
                fingerprints={**state['fingerprints'], company: commit['evaluated_material_sha256']},
                attempted=list(dict.fromkeys(state['attempted'] + active['request']['new_signatures'])))
            return None
        if outcome.status == 'NODE_ADOPTED':
            return None
        if outcome.status != 'NODE_COMPANY_COMMIT_REQUIRED':
            return self._finish_run(state, outcome.status, 'NEEDS_INPUT')
        focus = prepared.packet.planning_leaf_workset['node_scope']
        if 'other_item_roots' in focus:
            # The company gate is still open. Keep the read owner and its durable receipt.
            return self._run_result(state, outcome.status, 'NEEDS_INPUT')
        proof = persisted_node_adoption(self.session.store, self.session.store.packet(prepared.identity.work_item_id),
            focus['input'], owner['planning_sha256'], owner['item_id'])
        if proof is None or proof[0]['status'] == 'OPEN' or not focus.get('direct_child_proofs'):
            raise UnsafeResume('Updated parent lacks its adopted direct children')
        trace = [*state['trace'], dict(batch=state['batch'], round=state['round'], request=active['request'],
            results=active['bundle']['results'], effective_content_changed=True, node_gap_proof=owner['proof'],
            parent_proof=proof[1], direct_child_proofs=focus['direct_child_proofs'])]
        state = self._save_run(state, trace=trace, attempted=list(dict.fromkeys(
            state['attempted'] + active['request']['new_signatures'])))
        return self._finish_run(state, outcome.status, 'NEEDS_INPUT')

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
            unavailable = unavailable_items(typed_spec, state['company_results'])
            absent = {entry['company_id'] for entry in unavailable}
            result['answer_items'] = []
            result['mandatory_qualifiers'] = []
            for company in typed_spec.scope.companies:
                commit = self.session.store.latest_quality_commit(company)
                result['answer_items'].extend(r for r in answer_projection(typed_spec, commit, records) if r['company_id'] == company)
                if commit:
                    result['mandatory_qualifiers'].extend(commit['qualifiers'])
            result['contract_revision'] = self.session.codec.revision
            for row in (*result['answer_items'], *result['answer_coverage']):
                if row['company_id'] in absent and row['status'] == 'UNEVALUATED':
                    row['status'] = 'MATERIAL_UNAVAILABLE'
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
            if unavailable:
                result['stop_detail']['unavailable_items'] = unavailable
            if coverage := sample_coverage(typed_spec, result['answer_items']):
                result['stop_detail']['sample_coverage'] = coverage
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
        if state.get('node_gap') and status in {'READY_FOR_WRITER', 'LIMITED_READY_FOR_WRITER'}:
            status = 'NODE_GAP_UNRESOLVED'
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
                        from finresearch.workflow.orchestration.node_analysis import NodeGapPending, verify_gap_owner
                        try:
                            completed = [row for row in state['company_results'] if
                                         row.get('accepted_commit_id') or row.get('measurement', {}).get('absent_material_sha256')]
                            first = self.first_pass(planner_client,analysis_clients,analysis_hooks=analysis_hooks,
                                                    resumed=completed if state['trace'] else ())
                        except NodeGapPending as pending:
                            from finresearch.contracts.retrieval import RetrievalQuery
                            from finresearch.workflow.orchestration.quality_preparation import PreparationQueue
                            owner = pending.owner
                            plan = self.session.store.planning().accepted
                            need = owner['need']
                            doc = verify_gap_owner(self.assembler, owner)
                            query = RetrievalQuery(question=need['query'], company_id=need['company_id'],
                                reporting_year=need['fiscal_year'], as_of_date=plan.spec.scope.as_of.date(),
                                corpus_snapshot_id=plan.spec.source_snapshot_id, top_k=self.executor.sources.inputs.configs['ranking']['top_k'])
                            sources = self.executor.sources
                            # Public files enter this corpus only after their PDF and page hashes agree.
                            if (sources.corpus.eligible_documents(query) != [doc]
                                    or need['company_id'] != owner['company_id']
                                    or doc not in sources.inputs.local_filing_ids and doc not in sources.inputs.public_filing_entries):
                                raise UnsafeResume('Follow-up search is not confined to the adopted filing')
                            control.cursor.check_initial_revision(state)
                            prep = PreparationQueue(self.executor).load()
                            state = self._save_run(state, phase='ROUTE', node_gap=dict(owner, document_id=doc),
                                company_results=pending.completed,
                                expected_revision=self.session.store.revision, batch=max(state['batch'], prep['batch']))
                            continue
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
                            state = self._save_run(state, batch=max(state['batch'], prep['batch']))
                            plan = self.session.store.planning().accepted
                            commits = {c: self.session.store.latest_quality_commit(c) for c in plan.spec.scope.companies}
                            state = self._save_run(state, fingerprints={c: v['evaluated_material_sha256'] for c, v in commits.items() if v})
                        if first["status"] not in {"NEEDS_SUPPLEMENT","READY_FOR_WRITER","LIMITED_READY_FOR_WRITER"}:
                            if first["status"] in {"ANALYSIS_PENDING", "NODE_COMPANY_COMMIT_REQUIRED"}:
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
                        if state.get('node_gap'):
                            needs = [state['node_gap']['need']]
                        if not needs:
                            limited = any(row["status"] == 'CONTEXT_INSUFFICIENT' or any(
                                e["status"] != "MET" for e in self._company_evaluations(row, 'requirements'))
                                for row in state['company_results'])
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
                        if state.get('node_gap'):
                            state = self._save_run(state, phase='UPDATE', active=active, expected_revision=revision)
                            continue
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
                        if state.get('node_gap'):
                            outcome = self._update_open_leaf(state, plan, analysis_clients, supplement_hooks or {})
                            if outcome is not None:
                                return outcome
                            state = control.cursor.load()
                            continue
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
