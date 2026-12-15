"""One structured analysis entrance; explicit replay or opt-in LIVE transport."""
from dataclasses import dataclass, field
import json
from pydantic import ValidationError
from finresearch.contracts.analysis_v2 import AnalysisResponse, ValidationReport
from finresearch.contracts.metrics import stable_sha256
from finresearch.storage.research_store_v2 import encoded, CommitConflict
from finresearch.storage.session_store import task_lock, UnsafeResume
from finresearch.workflow.projection.analysis_packets import PreparedAnalysis
from finresearch.workflow.analysis.analysis_validation import validate_response
from finresearch.workflow.orchestration.session_executor import atomic_artifact
from finresearch.model.live_v2 import assert_role_client, invoke_role
from finresearch.workflow.analysis.analysis_diagnostics import DiagnosticTrace


@dataclass
class ReplayAnalysis:
    """Explicit development transport. Receives exactly the assembled messages."""
    response: object
    calls: list = field(default_factory=list)

    def send(self, messages):
        self.calls.append(json.loads(encoded(messages)))
        result = self.response(messages) if callable(self.response) else self.response
        return result if isinstance(result, str) else encoded(result)


@dataclass(frozen=True)
class AnalysisOutcome:
    status: str
    work_item_id: str
    report: ValidationReport | None = None
    response: AnalysisResponse | None = None
    commit: dict | None = None


class _RollbackValidation(Exception):
    pass


def _save_diagnostics(session, trace, *, accepted):
    """Sidecar only: does not change the packet, receipt or accepted proof."""
    report = trace.report(accepted=accepted).model_dump(mode='json')
    atomic_artifact(session.directory / 'analysis_diagnostics' / (stable_sha256(report) + '.json'),
                    encoded(report))
    return report


class UnifiedAnalysis:
    def __init__(self, session, assembler):
        if assembler.session is not session:
            raise ValueError("分析和组装必须使用同一Session")
        self.session, self.assembler = session, assembler

    def _record_model_result(self, prepared, category=None):
        from finresearch.workflow.experiments.experiment_calls import record_batch_result

        scope = (getattr(prepared.packet, 'planning_leaf_workset', None) or {}).get('node_scope', {})
        if scope.get('collection') != 'COLLECT_FACTS' or self.session.runtime.live_enabled:
            record_batch_result(self.session, prepared.identity.work_item_id, category)

    def _adopt_node(self, prepared, receipt, trace, after_validation):
        from finresearch.contracts.leaf_analysis import NODE_POSTORDER
        from finresearch.workflow.analysis.context_analysis import node_adoption_artifact, verify_task_ingress
        from finresearch.workflow.evidence.context_requirement_store import verify_requirement_binding
        identity, context = prepared.identity, prepared.context
        work = identity.work_item_id
        with task_lock(self.session.lock_path):
            self.session._check_inputs()
            store = self.session.store
            registration = store.packet(work)
            if (registration['identity'] != identity.model_dump(mode='json')
                    or store.work(work)['receipt'] != receipt
                    or registration.get('context_binding') != {'wire': NODE_POSTORDER, 'artifact_id': context['artifact_id']}):
                raise UnsafeResume('Node adoption requires the original registered receipt and evidence binding')
            with store.transaction() as conn:
                task = store._mutable(conn)
                if (store._revision(conn) != identity.input_revision
                        or task['manifest']['spec'] != prepared.packet.spec.model_dump(mode='json')):
                    raise CommitConflict('Node adoption belongs to an expired revision or goal')
                verify_task_ingress(self.session.directory, task['manifest'], context['analysis_ingress'])
                verify_requirement_binding(store, conn, prepared.packet, context)
                artifact = node_adoption_artifact(identity, context, receipt, diagnostics=trace)
            if after_validation:
                after_validation()
            self._record_model_result(prepared)
            atomic_artifact(self.session.directory / 'analysis_validation' / (stable_sha256(artifact) + '.json'), encoded(artifact))
        _save_diagnostics(self.session, trace, accepted='limitation_reason' not in artifact['node_adoption'])
        scope = prepared.packet.planning_leaf_workset
        final_tree = scope['trees'][-1]
        proof = artifact['node_adoption']
        root_handoff = (proof['item_id'] == final_tree['answer_item_id']
                        and proof['summary']['node_id'] == final_tree['root_id'] and proof['summary']['status'] != 'OPEN')
        if context.get('analysis_ingress', {}).get('company_roots') and len(scope['trees']) > 1:
            root_handoff = 'other_item_roots' in scope['node_scope']
            if root_handoff and proof['summary']['status'] == 'OPEN':
                return AnalysisOutcome('NODE_COMPANY_COMMIT_REQUIRED', work, ValidationReport.model_validate(artifact['report']))
        return AnalysisOutcome('NODE_ROOT_ADOPTED' if root_handoff else 'NODE_ADOPTED',
                               work, ValidationReport.model_validate(artifact['report']))

    def run(self, prepared: PreparedAnalysis, client: ReplayAnalysis, *, after_receipt=None,
            after_validation=None, after_commit=None, before_checkpoint_replace=None):
        """Actual messages -> raw durable receipt -> validated proposal -> unique CAS.

        There is no hypothesis/disclosure split, provider SDK, automatic output
        repair or paid model retry. Hooks are trusted fault-injection fixtures.
        """
        self.session.codec.require_stage('ANALYSIS', live=self.session.runtime.live_enabled)
        assert_role_client(self.session,client,ReplayAnalysis,'ANALYSIS')
        work = prepared.packet.work_item_id
        if prepared.status != "READY":
            return AnalysisOutcome("CONTEXT_INSUFFICIENT", work)
        actual = self.assembler.load(work)
        if actual != prepared:
            raise UnsafeResume("调用资料/消息不是唯一组装器登记内容")
        committed = self.session.store.analysis_result(prepared.operation_id)
        focus = (getattr(prepared.packet, 'planning_leaf_workset', None) or {}).get('node_scope') or {}
        if focus.get('collection') == 'COLLECT_FACTS' and not self.session.runtime.live_enabled:
            from finresearch.workflow.orchestration.node_analysis import collection_response
            with task_lock(self.session.lock_path):
                self.session._check_inputs()
                if self.session.research_control:
                    self.session.research_control.check_time()
                receipt = dict(identity=prepared.identity.model_dump(mode='json'), response=collection_response(focus),
                               mode='OFFLINE_FIXTURE', reservation=None, actual_cost='0')
                self.session.store.record_receipt(work, receipt)
        elif committed is None:
            receipt = invoke_role(self.session,work,client,prepared.messages,after_receipt=after_receipt)
        else:
            receipt = self.session.store.work(work)["receipt"]
            if receipt is None:
                raise UnsafeResume("提交后没有可靠分析回执")
        if receipt["identity"] != prepared.identity.model_dump(mode="json"):
            raise UnsafeResume("分析回执身份与实际消息不符")
        batch_failure = None
        context = getattr(prepared, 'context', None)
        trace = (DiagnosticTrace(prepared.identity.packet_sha256,
            receipt['response']['raw_text'], stable_sha256(receipt)) if context is not None else None)
        capture = None
        root_adopted = False
        if context is not None:
            from finresearch.workflow.analysis.context_analysis import registered_wire, CHOICE_WIRE, SHARED_CHOICE_WIRE
            if registered_wire(context) in {CHOICE_WIRE, SHARED_CHOICE_WIRE}:
                from finresearch.workflow.candidates.context_candidates import CandidateCapture
                capture = CandidateCapture(prepared, receipt)
        try:
            projection_map = ()
            context_proof = None
            if context is not None:
                if self.session.runtime.live_enabled:
                    raise ValueError('C4尚未开放LIVE执行')
                from finresearch.contracts.leaf_analysis import NODE_POSTORDER
                from finresearch.workflow.analysis.context_analysis import replay_context
                if registered_wire(context) == NODE_POSTORDER:
                    focus = prepared.packet.planning_leaf_workset['node_scope']
                    if committed is not None and 'child_adoptions' in focus:
                        # A crash can follow CAS before the first-pass cursor was saved.
                        # Recover the same registered work and immutable root proof.
                        from finresearch.workflow.analysis.context_analysis import node_adoption_artifact
                        proof = node_adoption_artifact(prepared.identity, context, receipt)
                        saved = self.session.directory / 'analysis_validation' / (stable_sha256(proof) + '.json')
                        if (committed['accepted_analysis']['identity'] != prepared.identity.model_dump(mode='json')
                                or saved.read_bytes() != encoded(proof).encode('utf-8')):
                            raise UnsafeResume('Committed company root differs from its published adoption')
                    else:
                        node = self._adopt_node(prepared, receipt, trace, after_validation)
                        if node.status != 'NODE_ROOT_ADOPTED':
                            return node
                    root_adopted = True
                    trace = DiagnosticTrace(prepared.identity.packet_sha256, receipt['response']['raw_text'], stable_sha256(receipt))
                composition_observer = None
                if 'repair' in context:
                    def composition_observer(composition):
                        value = {'contract_revision': 'context_repair_observation_1',
                            'identity': prepared.identity.model_dump(mode='json'),
                            'receipt_sha256': stable_sha256(receipt), 'composition': composition,
                            'formal_acceptance_granted': False}
                        atomic_artifact(self.session.directory / 'analysis_repair_compositions' /
                            (composition['composition_id'] + '.json'), encoded(value))
                response, normalization_map, context_proof = replay_context(prepared, context,
                    receipt['response']['raw_text'], diagnostics=trace,
                    candidate_observer=capture.observe if capture is not None else None,
                    composition_observer=composition_observer)
                report = ValidationReport(accepted=True, errors=())
            elif self.session.codec.quality:
                from finresearch.workflow.analysis.quality_model_selection import decode
                response, projection_map = decode(prepared.packet, receipt['response']['raw_text'])
                if projection_map:
                    atomic_artifact(self.session.directory / 'analysis_wire_projection' / f'{prepared.operation_id}.json',
                        encoded({'projection':projection_map, 'response':response.model_dump(mode='json')}))
            else:
                response = self.session.codec.response.model_validate_json(receipt["response"]["raw_text"])
            if context is None:
                report = validate_response(prepared, response, qualitative_judgments=self.session.runtime.live_enabled)
                normalization_map = ()
                if report.accepted and self.session.codec.quality:
                    from finresearch.workflow.analysis.quality_normalization import normalize_analysis
                    response, normalization_map = normalize_analysis(prepared.packet, response)
                    normalization_map = (*projection_map, *normalization_map)
                    report = validate_response(prepared, response)
        except (ValidationError, ValueError, KeyError, TypeError) as exc:
            if root_adopted:
                # The node was accepted. Preserve the independent company precommit
                # result without reclassifying its receipt or settling its budget twice.
                if committed is not None:
                    raise UnsafeResume("Committed company root cannot be reconstructed") from exc
                if trace.primary in {None, 'INTERNAL_ERROR'}:
                    raise
                report = ValidationReport(accepted=False, errors=(str(exc),))
                record = dict(work_item_id=work, packet_sha256=prepared.identity.packet_sha256,
                              receipt_sha256=stable_sha256(receipt), report=report.model_dump(mode='json'),
                              company_handoff=trace.report(accepted=False).model_dump(mode='json'))
                with task_lock(self.session.lock_path):
                    atomic_artifact(self.session.directory / 'analysis_validation' / (stable_sha256(record) + '.json'), encoded(record))
                return AnalysisOutcome('NODE_COMPANY_COMMIT_REQUIRED', work, report)
            batch_failure = 'JSON_SCHEMA' if isinstance(exc, (ValidationError, json.JSONDecodeError)) else None
            if trace is not None:
                if trace.primary is None:
                    trace.failed('INTERNAL_ERROR', exc)
                batch_failure = trace.report(accepted=False).budget_category
            response = None
            details = tuple(str(e['loc']) + ': ' + e['msg'] for e in exc.errors(include_input=False,include_context=False)) if isinstance(exc,ValidationError) else (str(exc),)
            prefix = ({'INTERNAL_ERROR': '内部校验错误：', 'ADOPTION_COVERAGE': '证据采用校验错误：'}.get(trace.primary, '结构/解析错误：')
                      if trace is not None else '结构/解析错误：')
            report = ValidationReport(accepted=False, errors=(prefix + type(exc).__name__, *details))
        except Exception as exc:
            if trace is not None:
                trace.failed('INTERNAL_ERROR', exc)
                diagnostic = _save_diagnostics(self.session, trace, accepted=False)
                if capture is not None:
                    capture.save(self.session, diagnostic)
                self._record_model_result(prepared, diagnostic['budget_category'])
            raise
        accepted_envelope = None
        if report.accepted and self.session.codec.quality:
            import hashlib
            from finresearch.contracts.quality_v1 import AcceptedAnalysisEnvelope
            envelope_type = AcceptedAnalysisEnvelope
            extra = {}
            if context is not None:
                from finresearch.contracts.context_analysis import AcceptedContextAnalysisEnvelope
                envelope_type = AcceptedContextAnalysisEnvelope
                extra['context_acceptance'] = context_proof
            accepted_envelope = envelope_type(identity=prepared.identity, response=response,
                raw_response_sha256=hashlib.sha256(receipt['response']['raw_text'].encode('utf-8')).hexdigest(),
                canonical_response_sha256=stable_sha256(response.model_dump(mode='json')),
                normalization_map=normalization_map, **extra)
            from finresearch.workflow.analysis.quality_analysis import content_review
            atomic_artifact(self.session.directory / 'analysis_content_review' / f'{prepared.operation_id}.json',
                encoded(content_review(prepared.packet, response)))
        commit_error = None
        if report.accepted and committed is None:
            # Reuse the exact U1 graph/CAS transaction as a rollback-only
            # preflight. No second graph validator or partial business writes.
            with task_lock(self.session.lock_path):
                self.session._check_inputs()
                try:
                    self.session.store.commit(response.proposal, accepted_envelope=accepted_envelope,
                        before_commit=lambda: (_ for _ in ()).throw(_RollbackValidation()))
                except _RollbackValidation:
                    if trace is not None:
                        trace.passed('COMMIT_CONFLICT')
                except (ValueError, CommitConflict) as exc:
                    if trace is not None:
                        trace.failed('COMMIT_CONFLICT' if isinstance(exc, CommitConflict)
                                     else 'BUSINESS_CONTRACT', exc)
                        batch_failure = trace.report(accepted=False).budget_category
                        if isinstance(exc, CommitConflict):
                            commit_error = exc
                    report = ValidationReport(accepted=False, errors=("台账契约拒绝：" + type(exc).__name__ + '：' + str(exc),))
        artifact = {"work_item_id": work, "packet_sha256": prepared.identity.packet_sha256,
                    "receipt_sha256": stable_sha256(receipt), "report": report.model_dump(mode="json")}
        company_precommit_failed = root_adopted and not report.accepted and 'other_item_roots' in focus
        if company_precommit_failed:
            artifact['company_handoff'] = trace.report(accepted=False).model_dump(mode='json')
        atomic_artifact(self.session.directory / "analysis_validation" / f"{stable_sha256(artifact)}.json", encoded(artifact))
        if trace is not None:
            diagnostic = _save_diagnostics(self.session, trace, accepted=report.accepted)
            if capture is not None:
                capture.save(self.session, diagnostic)
        if not report.accepted:
            if committed is not None:
                raise UnsafeResume("已提交回执无法通过原合同重验")
            if company_precommit_failed:
                if commit_error is not None:
                    raise commit_error
                return AnalysisOutcome('NODE_COMPANY_COMMIT_REQUIRED', work, report)
            self._record_model_result(prepared, batch_failure or ('ADOPTION_COVERAGE' if context is not None else 'ANALYSIS_CONTRACT'))
            if commit_error is not None:
                raise commit_error
            if trace is not None and trace.primary == 'INTERNAL_ERROR':
                raise UnsafeResume('INTERNAL_ERROR: validation stopped; raw receipt and diagnostics retained, no resend')
            return AnalysisOutcome("MODEL_OUTPUT_INVALID", work, report, response)
        if after_validation:
            after_validation()
        if committed is not None and committed["proposal"] != response.proposal.model_dump(mode="json"):
            raise UnsafeResume("唯一提交与原始回执不符")
        result = self.session.submit(response.proposal, accepted_envelope=accepted_envelope, after_commit=after_commit,
            before_checkpoint_replace=before_checkpoint_replace)
        self._record_model_result(prepared)
        return AnalysisOutcome("ACCEPTED", work, report, response, result)
