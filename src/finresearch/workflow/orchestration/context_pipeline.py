"""Explicit offline full-chain adapters; no old analysis/author fallback.

The canonical q1 ledger is reused without renaming its historical contract.
C4/C7 receipts, C5 obligations and C6 interpretation remain authoritative.
"""
import json

from finresearch.contracts.metrics import stable_sha256
from finresearch.contracts.research_v2 import PacketIdentity
from finresearch.storage.session_store import UnsafeResume, task_lock
from finresearch.storage.research_store_v2 import encoded, CommitConflict
from finresearch.workflow.projection.analysis_packets import AnalysisPacketAssembler
from finresearch.workflow.writing.final_packets import FinalPacketAssembler
from finresearch.workflow.writing.context_writer import (PIPELINE_SCOPE, PreparedContextArticle, writer_view,
                             execution_messages, _check_prepared)
from finresearch.workflow.analysis.context_analysis import load_context
from finresearch.workflow.orchestration.session_executor import atomic_artifact
from finresearch.workflow.orchestration.unified_research import UnifiedResearch
from finresearch.workflow.orchestration.context_profiles import context_profile, DEFAULT_CONTEXT_PROFILE, REVIEWED_CONTEXT_PROFILE


class ContextPipelineResearch(UnifiedResearch):
    @staticmethod
    def _nonwriter_status(reason):
        resource = reason.startswith('BATCH_') or reason in {
            'MODEL_CALL_LIMIT_WRITER_RESERVED', 'COST_LIMIT_WRITER_RESERVED', 'ELAPSED_TIME_LIMIT'}
        return 'RESOURCE_STOPPED' if resource else 'RESEARCH_PENDING'

    def _finish_run(self, state, status, reason):
        if status in {'READY_FOR_WRITER', 'LIMITED_READY_FOR_WRITER'}:
            spec = self.session.store.task()['manifest'].get('spec')
            companies = [c for c in spec['scope']['companies']
                         if any(c in i['company_ids'] for i in spec['answer_items'])] if spec else []
            absent = {row['company_id'] for row in state['company_results']
                      if row['status'] == 'CONTEXT_INSUFFICIENT'
                      and row.get('measurement', {}).get('absent_material_sha256')}
            commits = [self.session.store.latest_quality_commit(c) for c in companies if c not in absent]
            if not commits or any(not commit or commit['accepted_analysis'].get('contract_revision') != 'context_analysis_1'
                                    for commit in commits):
                status = self._nonwriter_status(reason)
        return super()._finish_run(state, status, reason)

    def _time_bound_result(self, state, result):
        from finresearch.workflow.orchestration.research_router import ResearchStop
        if result['stop_reason'] == 'ELAPSED_TIME_LIMIT':
            return dict(result, writer_budget_available=False)
        try:
            self.session.research_control.check_time()
        except ResearchStop as exc:
            if str(exc) != 'ELAPSED_TIME_LIMIT':
                raise
            # Reuse the original result projection, including normalized reason,
            # stop detail and resource classification. Do not extend a deadline.
            return dict(self._run_result(state, result['status'], 'ELAPSED_TIME_LIMIT'),
                        writer_budget_available=False)
        return result

    def _prepare_stop_result(self, state, result):
        if (getattr(self.executor.sources.inputs, 'context_profile', DEFAULT_CONTEXT_PROFILE) != REVIEWED_CONTEXT_PROFILE
                or result['status'] not in {'READY_FOR_WRITER', 'LIMITED_READY_FOR_WRITER'}):
            return super()._prepare_stop_result(state, result)
        from finresearch.workflow.writing.context_author import verified_analysis_materials
        from finresearch.workflow.analysis.context_readiness import assess_readiness
        with task_lock(self.session.lock_path):
            sources = self.executor.sources
            spec = sources.validate_session(self.session)
            if self.session.store.revision != result['research_revision']:
                raise CommitConflict('作者就绪检查前research revision变化')
            current, relations, commits, contexts = verified_analysis_materials(self.session, sources, spec, stop=result)
            # The original writer reservation also enforces this same elapsed
            # deadline. Refuse before publication; never expand the limit.
            result = self._time_bound_result(state, result)
            candidate = result
            from finresearch.workflow.analysis.context_limited import project_limited_stop
            candidate = project_limited_stop(self.session, self.executor, spec, current,
                commits, contexts, candidate, state)
            def assess(stop):
                return assess_readiness(spec, [r.model_dump(mode='json') for r in current],
                    relations, commits, contexts, sources.inputs.protocol,
                    sources.inputs.path(sources.inputs.config_paths['protocol']).read_bytes().decode('utf-8'),
                    stop, stable_sha256(sources.inputs.lock))
            checked = assess(candidate)
            timed = self._time_bound_result(state, candidate)
            if timed != candidate:
                result = candidate = timed
                checked = assess(candidate)
            if self.session.store.revision != result['research_revision']:
                raise CommitConflict('作者就绪检查期间research revision变化')
            final = candidate if checked.report.accepted else dict(result,
                status=self._nonwriter_status(result['stop_reason']),
                writer_blockers=list(checked.report.blockers), writer_budget_available=False)
            artifact = {'candidate_stop': candidate, 'readiness': checked.report.model_dump(mode='json'),
                        'final_status': final['status'], 'authority': 'DIAGNOSTIC_NOT_EXECUTION_PERMISSION'}
            atomic_artifact(self.session.directory / 'research_readiness' / (stable_sha256(artifact) + '.json'), encoded(artifact))
            return final


class ContextPipelineAssembler(AnalysisPacketAssembler):
    def __init__(self, session, sources, registries, *, analysis_ingress=None):
        super().__init__(session, sources)
        self.registries = registries
        self.message_format = 'ROLE_CONTEXT_SHARED_1'
        self.analysis_ingress = analysis_ingress

    def prepare(self, plan, bundle, company, work_item_id):
        if company not in self.registries:
            raise ValueError('EVIDENCE_REQUIREMENTS_REQUIRED:' + company)
        return self.prepare_context(plan, bundle, company, work_item_id,
                                    self.registries[company], message_format=self.message_format,
                                    analysis_ingress=self.analysis_ingress)

    def load(self, work_item_id):
        from finresearch.workflow.candidates.context_repair_ingress import replacement_work
        work_item_id = replacement_work(self.session, work_item_id)
        prepared = super().load(work_item_id)
        if getattr(prepared, 'context', None) is None:
            raise UnsafeResume('New pipeline cannot load a legacy analysis interpretation')
        if prepared.context.get('analysis_ingress') != self.analysis_ingress:
            raise UnsafeResume('Analysis packet differs from the task-frozen ingress')
        return prepared


class PipelineAuthor:
    """C5/C6 in the same task, OS lock, budget, writer hold and publication DB."""
    def __init__(self, final):
        self.final = final
        self.session, self.ledger = final.session, final.ledger
        self.marker = self.session.directory / 'pipeline_author.json'
        self.binding = None
        self.profile = context_profile(getattr(final.sources.inputs, 'context_profile', DEFAULT_CONTEXT_PROFILE))
        self.profile.validate_implementation()

    def _profile_binding(self, artifact):
        if artifact['archive']['protocol'].get('context_profile', DEFAULT_CONTEXT_PROFILE) != self.profile.name:
            raise UnsafeResume('Author protocol and workflow profile differ')
        if not self.profile.reviewed:
            return {}
        reports = artifact['handoff']['preflight'].get('requirement_fulfillments', {})
        hashes = {r['run_sha256'] for r in reports.values()}
        if not reports or len(hashes) != 1 or any(not r['author_ready'] for r in reports.values()):
            raise UnsafeResume('Reviewed author requires its complete current fulfillment reports')
        from finresearch.contracts.leaf_analysis import TABLE_VALUES_ONLY
        binding = {'profile_manifest_sha256': self.profile.digest, 'requirements_sha256': hashes.pop()}
        table_limits = [{'company_id': company, 'item_id': row['item_id'], 'facet_id': row['facet_id']}
                        for company, report in sorted(reports.items()) for row in report['outcomes']
                        if row['reason'] == TABLE_VALUES_ONLY and row['disposition'] == 'ALLOWED_LIMITED']
        if table_limits:
            binding['table_context_limits'] = table_limits
        return binding

    def prepare(self):
        if self.marker.exists():
            return self.load()
        handoff = self.final.prepare_context_handoff(message_format='ROLE_CONTEXT_SHARED_1')
        if handoff.status != 'READY':
            return handoff
        artifact = handoff.artifact
        binding = {'workflow': self.profile.name, 'execution_scope': PIPELINE_SCOPE,
                   'c5_artifact_id': handoff.artifact_id,
                   'parent_task_id': self.session.store.task()['manifest']['task_id'],
                   'input_revision': self.session.store.revision, **self._profile_binding(artifact)}
        stage_id = stable_sha256(binding)
        with task_lock(self.session.directory / 'research.lock'):
            with task_lock(self.session.lock_path):
                self.session._check_inputs()
                contexts = {}
                for company, commit in artifact['archive']['commits'].items():
                    identity = PacketIdentity.model_validate(commit['accepted_analysis']['identity'])
                    actual, raw = self.session.read_packet_artifact(identity.work_item_id)
                    if identity != actual:
                        raise UnsafeResume('Current C4 identity changed before author freeze')
                    contexts[company] = load_context(self.session.directory, identity,
                                                     self.session.codec.packet.model_validate(raw))
                packet = writer_view(artifact, 'pipeline-writer-' + stage_id[:24], contexts, stage_id,
                                     execution_scope=PIPELINE_SCOPE)
                if self.profile.reviewed:
                    policy = {**packet.context_policy, 'context_profile': self.profile.name,
                              **self._profile_binding(artifact)}
                    # Only newly frozen writer messages opt in. Existing stage identities still replay.
                    if policy.get('table_context_limits'):
                        policy['project_table_context_limits'] = True
                    packet = packet.model_copy(update={'context_policy': policy})
                messages, schema, measurement = execution_messages(artifact, packet, stage_id)
                # Register outside this non-reentrant session lock below.
        identity = self.session.register_packet(packet, prompt_sha256=stable_sha256(messages),
            schema_sha256=stable_sha256(schema), model_config_sha256=stable_sha256({
                'transport': 'OFFLINE_FIXTURE', 'pipeline': binding}),
            interpretation_sha256=stable_sha256({'pipeline_author': binding, 'c6': 'context-writer-1-offline'}))
        atomic_artifact(self.session.directory / 'author_messages' / (identity.prompt_sha256 + '.json'), encoded(messages))
        marker = {'binding': binding, 'identity': identity.model_dump(mode='json'),
                  'packet': packet.model_dump(mode='json'), 'messages': messages, 'measurement': measurement}
        with task_lock(self.session.lock_path):
            self.session._check_inputs()
            # Both writes are idempotent. A crash between them restores the same
            # identity; a different revision is rejected by ledger.freeze.
            atomic_artifact(self.marker, encoded(marker))
            self.ledger.freeze(identity.model_dump(mode='json'))
        return self.load()

    def load(self):
        from finresearch.workflow.writing.context_writer_repair_ingress import load as load_repair
        return load_repair(self, self.load_base())

    def load_base(self):
        marker = json.loads(self.marker.read_text(encoding='utf-8'))
        binding = marker['binding']
        if (binding['workflow'] != self.profile.name
                or binding['execution_scope'] != PIPELINE_SCOPE
                or binding['parent_task_id'] != self.session.store.task()['manifest']['task_id']
                or binding['input_revision'] != self.session.store.revision):
            raise UnsafeResume('Pipeline author binding changed')
        path = self.session.directory / 'author_handoffs' / (binding['c5_artifact_id'] + '.json')
        artifact = json.loads(path.read_text(encoding='utf-8'))
        if stable_sha256(artifact) != binding['c5_artifact_id']:
            raise UnsafeResume('Pipeline C5 artifact changed')
        extra = self._profile_binding(artifact)
        if (set(binding) != {'workflow', 'execution_scope', 'c5_artifact_id', 'parent_task_id', 'input_revision'} | set(extra)
                or any(binding.get(k) != v for k, v in extra.items())):
            raise UnsafeResume('Author profile manifest or frozen requirements changed')
        if self.profile.reviewed:
            # Callers may already hold research.lock. Rebuild under only the
            # session lock, using C5's lock-free assembler, not its lock wrapper.
            from finresearch.workflow.projection.context_role_view import WRITER_TEXT_SCHEMA_KEY
            from finresearch.workflow.writing.context_author import _assemble, rebuild_published_handoff
            projection = artifact['projection']
            with task_lock(self.session.lock_path):
                rebuild = (rebuild_published_handoff if self.session.store.task()['status'] in {'COMPLETED', 'PARTIAL'}
                           else _assemble)
                if rebuild(self.final, message_format=projection.get('message_format'),
                           share_writer_text=projection['schema'].get(WRITER_TEXT_SCHEMA_KEY) is True) != artifact:
                    raise UnsafeResume('Reviewed author no longer matches current C4/C5 authority')
        packet = self.session.codec.writer_packet.model_validate(marker['packet'])
        identity = PacketIdentity.model_validate(marker['identity'])
        actual, raw = self.session.read_packet_artifact(identity.work_item_id)
        if (actual != identity or raw != marker['packet']
                or packet.context_policy.get('execution_scope') != PIPELINE_SCOPE
                or packet.context_policy['stage_id'] != stable_sha256(binding)):
            raise UnsafeResume('Pipeline author packet changed')
        if self.profile.reviewed and any(packet.context_policy.get(k) != v for k, v in
                {'context_profile': self.profile.name, **extra}.items()):
            raise UnsafeResume('Author checking view has a mixed profile binding')
        prepared = PreparedContextArticle('READY', packet, marker['messages'], identity, marker['measurement'], artifact)
        _check_prepared(prepared)
        if self.ledger.get('freeze') is None:
            with task_lock(self.session.lock_path):
                self.session._check_inputs()
                self.ledger.freeze(identity.model_dump(mode='json'))
        if self.ledger.get('freeze') != identity.model_dump(mode='json'):
            raise UnsafeResume('Pipeline author freeze differs from original packet')
        self.binding = binding
        return prepared


def compile_page_requirements(sources, plan, company, declarations):
    """Freeze reviewed physical ranges, never register them as acquired facts.

    Callers explicitly provide confirmation/authority/closure. This only checks
    source identity, scope, line bounds and constructs the existing C2 registry.
    """
    from finresearch.contracts.context_quality_v2 import QuestionEvidenceRequirement
    from finresearch.workflow.evidence.context_evidence import build_registry
    from finresearch.workflow.orchestration.material_verification import excerpt
    from finresearch.workflow.evidence.evidence_units import register_sections
    packet = {'spec': plan.spec.model_dump(mode='json'), 'company_id': company,
              'records': [], 'source_sections': [s.model_dump(mode='json') for s in register_sections(sources)]}
    records, requirements = {}, []
    for declaration in declarations:
        if declaration['company_id'] != company:
            raise ValueError('Reviewed requirement belongs to another company')
        if declaration.get('scope_review') is not None and getattr(sources.inputs, 'context_profile', DEFAULT_CONTEXT_PROFILE) != REVIEWED_CONTEXT_PROFILE:
            raise ValueError('Scope review requires the explicit reviewed context profile')
        requirement = {k: v for k, v in declaration.items() if k not in {'facets', 'scope_review'}}
        facets = []
        for facet in declaration.get('facets', []):
            if 'planning_bindings' in facet and getattr(sources.inputs, 'planning_ingress', None) is None:
                raise ValueError('Planning evidence bindings require the explicit question-tree format')
            if 'activation_rule' in facet and getattr(sources.inputs, 'context_profile', DEFAULT_CONTEXT_PROFILE) != 'CONTEXT_PIPELINE_OFFLINE_2':
                raise ValueError('Typed activation rules require the explicit reviewed context profile')
            if ('amount_rules' in facet or 'writer_facts' in facet) and getattr(sources.inputs, 'context_profile', DEFAULT_CONTEXT_PROFILE) != 'CONTEXT_PIPELINE_OFFLINE_2':
                raise ValueError('Amount rules require the explicit reviewed context profile')
            groups = []
            for alternative in facet.get('alternatives', []):
                ranges = []
                for window in alternative:
                    if set(window) != {'document_id', 'pdf_page', 'line_start', 'line_end'}:
                        raise ValueError('Physical requirement contains unknown range fields')
                    if any(type(window[k]) is not int or window[k] <= 0 for k in ('pdf_page', 'line_start', 'line_end')):
                        raise ValueError('Physical page and line coordinates must be positive strict integers')
                    row = excerpt(sources, plan.spec, window['document_id'], window['pdf_page'],
                                  window['line_start'], window['line_end'])
                    if row['payload']['company_id'] != company:
                        raise ValueError('Reviewed range crosses company')
                    ref = {'record_id': row['record_id'], 'version': 1, 'kind': 'EVIDENCE'}
                    records[stable_sha256(ref)] = {'ref': ref, 'lifecycle': 'CURRENT', 'payload': row['payload']}
                    loc = row['payload']['locators'][0]
                    ranges.append({'source_ref': ref, 'locator_index': 0,
                        **{k: loc[k] for k in ('document_id', 'document_sha256', 'snapshot_id', 'pdf_page')},
                        'start': 0, 'end': len(loc['text'])})
                groups.append(ranges)
            facets.append({**{k: v for k, v in facet.items()
                if k not in {'alternatives', 'activation_rule', 'amount_rules', 'writer_facts', 'planning_bindings'}},
                'alternatives': groups})
        requirements.append(QuestionEvidenceRequirement.model_validate(requirement | {'facets': facets}))
    packet['records'] = [records[k] for k in sorted(records)]
    registry = build_registry(packet, requirements)
    return {'declarations': declarations, 'registry': registry.model_dump(mode='json'),
            'reference_packet': packet, 'authority': 'REVIEWED_REFERENCE_NOT_TASK_ACQUISITION'}
