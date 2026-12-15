"""Durable send-before-response exchange for the complete context pipeline.

No provider SDK, credentials, network sender or synthetic financial prose lives
here. A caller inspects the exact messages and submits an identity-bound reply.
"""
import hashlib
import json
import os
import uuid
from pathlib import Path

from finresearch.contracts.metrics import stable_sha256
from finresearch.contracts.loop_v2 import LoopLimits, ResearchReply
from finresearch.contracts.materials_v2 import PlanningReply
from finresearch.contracts.research_v2 import PlanningRequest, RuntimePolicy
from finresearch.contracts.experiment import BatchAuthorization
from finresearch.model.experiment_budget import ExperimentBudget, BatchLimit
from finresearch.storage.local_paths import io_path
from finresearch.storage.session_store import UnsafeResume, task_lock
from finresearch.storage.research_store_v2 import encoded, CommitConflict, ResearchStoreV2
from finresearch.workflow.orchestration.unified_session import UnifiedSession
from finresearch.workflow.orchestration.unified_inputs import UnifiedInputs, UnifiedSources
from finresearch.workflow.orchestration.research_planner import ResearchPlanner, ReplayPlanner
from finresearch.workflow.orchestration.material_executor import MaterialExecutor
from finresearch.workflow.orchestration.research_router import ResearchControl, ResearchStop
from finresearch.workflow.analysis.unified_analysis import ReplayAnalysis
from finresearch.workflow.writing.article_writer import ArticleWriter, ReplayWriter
from finresearch.workflow.writing.article_publication import ArticlePublication
from finresearch.workflow.writing.final_packets import FinalPacketAssembler
from finresearch.workflow.orchestration.context_pipeline import (ContextPipelineAssembler, ContextPipelineResearch,
    PipelineAuthor, compile_page_requirements)
from finresearch.workflow.experiments.experiment_calls import attach_batch
from finresearch.workflow.orchestration.session_executor import atomic_artifact, validate_input_lock
from finresearch.workflow.orchestration.input_check_scope import input_check_scope, static_input_scope
from finresearch.workflow.orchestration.context_profiles import context_profile as select_context_profile
from finresearch.workflow.evidence.context_requirement_store import ContextRequirementStore

WORKFLOW = 'CONTEXT_PIPELINE_OFFLINE_1'
LOCAL_EVIDENCE_SCOPE = 'REGISTERED_COMPANIES_V1'
MODEL = {'transport': 'OFFLINE_FIXTURE', 'model': 'IDENTITY_BOUND_RESPONSE_EXCHANGE', 'attempts': 1}
CODE_ROOT = io_path(__file__).parents[3]


def _code_inventory():
    return {p.relative_to(CODE_ROOT).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted((CODE_ROOT / 'src').rglob('*.py'))}


IMPORTED_CODE = _code_inventory()


def _check_implementation(root):
    if root != CODE_ROOT:
        raise ValueError('Source root must be the actual imported package checkout')
    if input_check_scope() is not None:
        paths = {p.relative_to(root).as_posix() for p in (root / 'src').rglob('*.py')}
        if paths != IMPORTED_CODE.keys():
            raise UnsafeResume('Source inventory changed since import')
        validate_input_lock(root, IMPORTED_CODE)
    elif _code_inventory() != IMPORTED_CODE:
        raise UnsafeResume('Code changed since import; restart the interface process before execution')


def _read(path):
    return json.loads(path.read_text(encoding='utf-8'))


def _immutable(path, data):
    if path.exists() and _read(path) != data:
        raise CommitConflict('Immutable interface artifact differs: ' + path.name)
    atomic_artifact(path, encoded(data))


class PipelineSession(UnifiedSession):
    def register_packet(self, packet, **kwargs):
        # The offline interface has a single explicitly frozen exchange model,
        # while prompt/schema/interpretation/runtime retain their own identities.
        kwargs['model_config_sha256'] = stable_sha256(MODEL)
        return super().register_packet(packet, **kwargs)


class _AnalysisClients:
    def __init__(self, pipeline):
        self.pipeline = pipeline
        self.pending = None

    def get(self, company):
        return self.get_prepared(company, None, session=None)

    def get_prepared(self, company, prepared, *, session):
        """Select transport for the packet just verified by this analysis step."""
        s = self.pipeline.session
        works = [s.store.packet(w)['identity'] for w in s.store.work_ids()]
        candidates = [i for i in works if i['role'] == 'ANALYSIS' and i['company_id'] == company]
        pending = [i for i in candidates if s.store.work(i['work_item_id'])['receipt'] is None]
        from finresearch.workflow.candidates.context_repair_ingress import replacement_work
        pending = [i for i in pending if replacement_work(s, i['work_item_id']) == i['work_item_id']]
        if not pending:
            return ReplayAnalysis('{}')  # An existing accepted receipt is reused.
        if len(pending) != 1:
            raise UnsafeResume('More than one uncalled analysis for this company')
        identity = pending[0]
        # Reuse only the current registered packet, within the same synchronous
        # handoff. The receipt and subsequent execution run their own guards.
        if (session is not s or prepared is None or prepared.status != 'READY'
                or prepared.identity.model_dump(mode='json') != identity
                or identity['input_revision'] != s.store.revision
                or stable_sha256(prepared.messages) != identity['prompt_sha256']):
            prepared = self.pipeline.assembler.load(identity['work_item_id'])
        scope = (prepared.packet.planning_leaf_workset or {}).get('node_scope') or {}
        if scope.get('collection') == 'COLLECT_FACTS':
            return ReplayAnalysis(None)  # Local reduction. No external request or model budget.
        reply = self.pipeline._response(identity)
        if reply is None:
            self.pipeline.session.batch_calls.check_research_capacity()
            self.pending = self.pipeline._request(identity, prepared.messages, prepared.measurement,
                context=prepared.context)
            return None
        return ReplayAnalysis(reply)


class ResearchPipeline:
    """Public new/create/open/advance/submit/status/cancel/reply API.

    Paths are trusted application arguments. HTTP never accepts filesystem paths
    from model replies. Every run has one immutable config and one batch ledger.
    """
    @staticmethod
    def read_archive(source_root, directory):
        """Verify original publication bytes without constructing an executor."""
        from finresearch.storage.publication_archive import read_archive
        return read_archive(source_root, directory)

    @classmethod
    @static_input_scope()
    def create(cls, source_root, directory, request, envelope, *, context_profile=WORKFLOW, analysis_ingress=None,
               publication_review=None, planning_ingress=None, public_filing_policy=None):
        root, directory = io_path(source_root), io_path(directory)
        _check_implementation(root)
        profile = select_context_profile(context_profile)
        profile.validate_implementation()
        from finresearch.workflow.orchestration.context_profiles import analysis_ingress_manifest
        ingress = analysis_ingress_manifest(profile.name, analysis_ingress)
        from finresearch.contracts.planning_tree import QUESTION_TREE_V1
        if planning_ingress is not None and (planning_ingress != QUESTION_TREE_V1 or not profile.reviewed):
            raise ValueError('Question-tree planning requires QUESTION_TREE_V1 under CONTEXT_PIPELINE_OFFLINE_2')
        from finresearch.workflow.review.context_article_review import REVIEW_MODE
        if publication_review is not None and publication_review != REVIEW_MODE:
            raise ValueError('Unknown explicit publication review mode')
        if public_filing_policy is not None:
            from finresearch.workflow.orchestration.public_filings import PublicFilingPolicy
            if planning_ingress != QUESTION_TREE_V1:
                raise ValueError('Public filing retrieval requires explicit question-tree planning')
            public_filing_policy = PublicFilingPolicy.model_validate(public_filing_policy).model_dump(mode='json')
        request = PlanningRequest.model_validate(request)
        if request.explicit_scope is None:
            raise ValueError('Interface creation requires explicit supported scope; question ambiguity can still request clarification')
        if set(envelope) != {'limits', 'maximum_message_utf8_bytes', 'maximum_response_utf8_bytes', 'maximum_output_tokens'}:
            raise ValueError('Explicit offline envelope requires four known fields')
        limits = LoopLimits.model_validate(envelope['limits'])
        for field in ('maximum_message_utf8_bytes', 'maximum_response_utf8_bytes', 'maximum_output_tokens'):
            if type(envelope[field]) is not int or envelope[field] <= 0:
                raise ValueError('Offline envelope requires finite positive integers')
        if directory.exists():
            raise FileExistsError('Use open for an existing run; no reset or overwrite')
        # Never create a run inside evidence, source, historical runs or the
        # archive. The supported output root is storage/pipeline_runs.
        output_root = root / 'storage/pipeline_runs'
        if directory == output_root or not directory.is_relative_to(output_root):
            raise ValueError('New runs must be below storage/pipeline_runs')
        directory.mkdir(parents=True)
        config = {'workflow': profile.name, 'source_root': str(root), 'directory': str(directory),
                  'request': request.model_dump(mode='json'), 'envelope': envelope, 'public_model': MODEL}
        if profile.reviewed:
            config['profile_manifest'] = profile.manifest()
        if public_filing_policy is not None:
            config['public_filing_policy'] = public_filing_policy
        if ingress is not None:
            config['analysis_ingress'] = ingress
        if planning_ingress is not None:
            config['planning_ingress'] = planning_ingress
            if public_filing_policy is None:
                config['local_evidence_scope'] = LOCAL_EVIDENCE_SCOPE
        if publication_review is not None:
            config['publication_review'] = publication_review
        _immutable(directory / 'pipeline.json', config)
        _immutable(directory / 'pipeline_identity.json', {'sha256': stable_sha256(config)})
        return cls.open(directory, _new=True)

    @classmethod
    @static_input_scope()
    def open(cls, directory, *, _new=False):
        self = cls()
        self.directory = io_path(directory)
        config_bytes = (self.directory / 'pipeline.json').read_bytes()
        identity_bytes = (self.directory / 'pipeline_identity.json').read_bytes()
        self.config = json.loads(config_bytes)
        self.profile = select_context_profile(self.config['workflow'])
        self.profile.validate_implementation()
        from finresearch.workflow.orchestration.context_profiles import validate_analysis_ingress
        self.analysis_ingress = validate_analysis_ingress(self.profile.name, self.config.get('analysis_ingress'))
        from finresearch.workflow.review.context_article_review import REVIEW_MODE
        if 'publication_review' in self.config and self.config['publication_review'] != REVIEW_MODE:
            raise UnsafeResume('Original publication review mode is invalid')
        if 'analysis_ingress' in self.config and self.analysis_ingress is None:
            raise UnsafeResume('Explicit analysis ingress cannot be null or removed')
        from finresearch.contracts.planning_tree import QUESTION_TREE_V1
        self.planning_ingress = self.config.get('planning_ingress')
        if 'planning_ingress' in self.config and (self.planning_ingress != QUESTION_TREE_V1 or not self.profile.reviewed):
            raise UnsafeResume('Original question-tree planning format is invalid')
        if (('profile_manifest' in self.config) != self.profile.reviewed
                or self.profile.reviewed and self.config['profile_manifest'] != self.profile.manifest()):
            raise UnsafeResume('Original profile version combination missing or changed')
        if (json.loads(identity_bytes) != {'sha256': stable_sha256(self.config)}
                or self.config['public_model'] != MODEL
                or self.config['directory'] != str(self.directory)):
            raise UnsafeResume('Interface identity/path/config changed')
        if _new and {p.name for p in self.directory.iterdir()} != {'pipeline.json', 'pipeline_identity.json'}:
            raise UnsafeResume('Initialization cannot replace an existing task or its ledgers')
        self.root = io_path(self.config['source_root'])
        _check_implementation(self.root)
        self.envelope = self.config['envelope']
        self.limits = LoopLimits.model_validate(self.envelope['limits'])
        if 'public_filing_policy' in self.config and self.config['public_filing_policy'] is None:
            raise UnsafeResume('Original public filing policy cannot be null')
        local_companies = None
        if 'local_evidence_scope' in self.config:
            if self.config['local_evidence_scope'] != LOCAL_EVIDENCE_SCOPE:
                raise UnsafeResume('Unknown local evidence scope')
            request = PlanningRequest.model_validate(self.config['request'])
            if request.explicit_scope is None:
                raise UnsafeResume('Local evidence requires the original explicit task scope')
            local_companies = request.explicit_scope.companies
        self.inputs = UnifiedInputs(self.root, context_profile=self.profile.name, planning_ingress=self.planning_ingress,
                                    public_filing_policy=self.config.get('public_filing_policy'),
                                    local_companies=local_companies)
        if self.analysis_ingress is not None or self.planning_ingress is not None or 'publication_review' in self.config:
            # Config has no input-lock or packet digest, so this is one-way:
            # frozen config -> original task input lock -> C2 -> C3 -> receipt.
            # Removing/re-hashing the config cannot match the original DB lock.
            for name, raw in (('pipeline.json', config_bytes), ('pipeline_identity.json', identity_bytes)):
                self.inputs.lock[(self.directory / name).relative_to(self.root).as_posix()] = hashlib.sha256(raw).hexdigest()
        if self.inputs.protocol['version'] != self.profile.protocol_version:
            raise UnsafeResume('Protocol does not match the explicit workflow version combination')
        task = self.directory / 'research'
        if not _new and not (task / 'session.sqlite').is_file():
            raise UnsafeResume('Original research database missing; do not reset')
        if not _new:
            original = ResearchStoreV2.read_task_header(task / 'session.sqlite')
            if original['manifest']['input_lock'] != self.inputs.lock:
                raise UnsafeResume('Source/code/configuration changed; create a new run')
            validate_input_lock(self.root, original['manifest']['input_lock'])
        self.sources = UnifiedSources(self.inputs)
        maximum = self.envelope['maximum_message_utf8_bytes']
        self.session = PipelineSession(task, self.root, RuntimePolicy(
            maximum_message_utf8_bytes=maximum, maximum_context_utf8_bytes=maximum), contract_revision='unified_quality_1')
        self.requirements = ContextRequirementStore(self.session, self.sources) if self.profile.reviewed else None
        self.planner = ResearchPlanner(self.session, self.inputs, requirements=self.requirements,
             allow_local_item_limits=bool((self.analysis_ingress or {}).get('company_roots')))
        if _new:
            self.planner.start(PlanningRequest.model_validate(self.config['request']))
            if self.profile.reviewed:
                ContextRequirementStore.initialize(self.session, self.sources)
            else:
                with self.session.store.transaction() as conn:
                    conn.execute('CREATE TABLE pipeline_requirements (company TEXT PRIMARY KEY, payload TEXT NOT NULL, digest TEXT NOT NULL)')
        else:
            manifest = self.session.store.task()['manifest']
            if manifest['input_lock'] != self.inputs.lock:
                raise UnsafeResume('Source/code/configuration changed; create a new run')
            validate_input_lock(self.root, manifest['input_lock'])
            if not (task / 'research_budget.sqlite').is_file():
                raise UnsafeResume('Original task budget database missing; do not reset')
            if self.requirements is not None:
                self.requirements.check_initialized()
        scope = self.config['request']['explicit_scope']
        policy = BatchAuthorization(batch_id='pipeline-' + stable_sha256(self.config)[:24], mode='OFFLINE_SIMULATED',
            ledger_root=str(self.directory / 'batch'), scope_sha256=stable_sha256(scope),
            currency_limit=self.limits.simulated_currency_limit, maximum_calls=self.limits.maximum_total_model_calls,
            maximum_consecutive_failures=1, allowed_model_config_sha256=(stable_sha256(MODEL),),
            role_envelopes={r: {'maximum_wire_utf8_bytes': maximum,
                'maximum_output_tokens': self.envelope['maximum_output_tokens'],
                'maximum_call_reserve': self.limits.writer_reserved_cost} for r in ('PLANNER', 'ANALYSIS', 'WRITER')},
            maximum_full_tasks=1, maximum_stage_experiments=1, failure_limits={},
            authorization_subject='OFFLINE_RESPONSE_EXCHANGE_NO_SUPPLIER_AUTHORIZATION')
        if not _new and not ExperimentBudget.canonical_path(policy).is_file():
            raise UnsafeResume('Original batch database missing; do not reset')
        self.batch = ExperimentBudget.open(policy)
        attach_batch(self.session, self.batch)
        self.session.research_control = ResearchControl(self.session, self.limits)
        self.public_filings = None
        if self.inputs.public_filing_policy is not None:
            from finresearch.workflow.orchestration.public_filings import PublicFilingPreparation
            self.public_filings = PublicFilingPreparation(self.session, self.sources)
        self.registries = {}
        with task_lock(self.directory / 'interface.lock'):
            if not _new and self.public_filings is not None:
                self.public_filings.prepare_disclosures()
            self._load_requirements()
            if not _new and self.public_filings is not None:
                self.public_filings.prepare(self._requirement_snapshot)
        self.assembler = ContextPipelineAssembler(self.session, self.sources, self.registries,
                                                 analysis_ingress=self.analysis_ingress)
        self.engine = ContextPipelineResearch(self.planner, MaterialExecutor(self.session, self.sources), self.assembler)
        self.author = PipelineAuthor(FinalPacketAssembler(self.session, self.assembler))
        return self

    def _check_profile(self):
        from finresearch.workflow.orchestration.context_profiles import validate_analysis_ingress
        if validate_analysis_ingress(self.profile.name, self.config.get('analysis_ingress')) != self.analysis_ingress:
            raise UnsafeResume('Original task analysis ingress changed')
        if (_read(self.directory / 'pipeline.json') != self.config
                or _read(self.directory / 'pipeline_identity.json') != {'sha256': stable_sha256(self.config)}
                or self.config['workflow'] != self.profile.name
                or self.inputs.context_profile != self.profile.name
                or self.config.get('planning_ingress') != self.inputs.planning_ingress
                or self.profile.reviewed and self.config.get('profile_manifest') != self.profile.manifest()):
            raise UnsafeResume('Original interface profile/config changed; no live-instance reinterpretation')

    def _load_requirements(self):
        """Caller holds interface.lock; the same task DB owns the freeze.

        JSON files are exact exports. A missing export can be reconstructed from
        the original committed payload, never from guessed or weaker criteria.
        A missing/corrupt authoritative table, extra export, or conflict rejects.
        """
        if self.profile.reviewed:
            with self.session.store.transaction() as conn:
                if conn.execute("SELECT 1 FROM sqlite_master WHERE name='pipeline_requirements'").fetchone():
                    raise UnsafeResume('Reviewed profile cannot mix the legacy requirement authority')
            if any((self.directory / 'requirements').glob('*.json')):
                raise UnsafeResume('Reviewed profile cannot infer authority from legacy exports')
            read = (self.requirements.read_published if self.session.store.task()['status'] in {'COMPLETED', 'PARTIAL'}
                    else self.requirements.read_review)
            snapshot = read(require_complete=False)
            self._requirement_snapshot = snapshot
            self.registries.clear()
            self.registries.update({c.company_id: c.reference_artifact['registry'] for c in snapshot.companies})
            return
        with self.session.store.transaction() as conn:
            if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='pipeline_requirements'").fetchone():
                raise UnsafeResume('Original requirements ledger missing; do not reset from exports')
            rows = conn.execute('SELECT company,payload,digest FROM pipeline_requirements ORDER BY company').fetchall()
        expected, registries = set(), {}
        plan = self.session.store.planning().accepted
        for company, payload, digest in rows:
            saved = json.loads(payload)
            if stable_sha256(saved) != digest or saved['company_id'] != company or plan is None:
                raise UnsafeResume('Frozen requirements ledger digest or goal mismatch')
            rebuilt = compile_page_requirements(self.sources, plan, company, saved['declarations'])
            if saved['artifact'] != rebuilt:
                raise UnsafeResume('Reviewed evidence requirements changed')
            expected.add(digest + '.json')
            _immutable(self.directory / 'requirements' / (digest + '.json'), saved)
            registries[company] = rebuilt['registry']
        if {p.name for p in (self.directory / 'requirements').glob('*.json')} != expected:
            raise UnsafeResume('Unbound requirements export; cannot replace the original ledger')
        self.registries.clear()
        self.registries.update(registries)

    def _request(self, identity, messages, measurement, *, context=None):
        # Recovering a prepared packet must not authorize a new external effect
        # after the original task deadline. Reliable replies take _response first.
        self.session.research_control.check_time()
        identity = identity.model_dump(mode='json') if hasattr(identity, 'model_dump') else identity
        data = {'request_id': stable_sha256(identity), 'identity': identity, 'messages': messages,
                'measurement': measurement, 'workflow': self.profile.name, 'network_send': False}
        if context is not None and 'repair' in context:
            data['offline_repair_only'] = True
            data['repair_registration'] = {'state': 'REGISTERED',
                'version': context['repair']['version'],
                'scope_id': context['repair']['freeze']['scope']['scope_id'],
                'freeze_id': context['repair']['freeze']['freeze_id']}
        data = json.loads(encoded(data))
        _immutable(self.directory / 'requests' / (data['request_id'] + '.json'), data)
        return data

    def _response(self, identity):
        key = stable_sha256(identity)
        path = self.directory / 'responses' / (key + '.json')
        if not path.exists():
            return None
        response = _read(path)
        if response['request_id'] != key or response['sha256'] != hashlib.sha256(response['raw_text'].encode('utf-8')).hexdigest():
            raise UnsafeResume('External response identity/content changed')
        return response['raw_text']

    def _save(self, status, **fields):
        value = {'workflow': self.profile.name, 'status': status, 'paid_calls': 0,
                 'semantic_certification': False, **fields}
        if self.planning_ingress is not None:
            value = self._planning_status(value)
        # Immutable states plus a small replaceable digest pointer; archives are
        # never appended to the model messages.
        key = stable_sha256(value)
        _immutable(self.directory / 'states' / (key + '.json'), value)
        pointer = self.directory / 'state.json'
        temporary = pointer.with_name('state-' + uuid.uuid4().hex + '.tmp')
        try:
            with temporary.open('xb') as stream:
                stream.write(encoded({'sha256': key}).encode('utf-8'))
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, pointer)
        finally:
            if temporary.exists(): temporary.unlink()
        return json.loads(encoded(value))

    def status(self):
        self._check_profile()
        if not (self.directory / 'state.json').exists():
            value = {'workflow': self.profile.name, 'status': 'CREATED', 'paid_calls': 0}
            return self._planning_status(value) if self.planning_ingress is not None else value
        key = _read(self.directory / 'state.json')['sha256']
        if not isinstance(key, str) or len(key) != 64 or any(c not in '0123456789abcdef' for c in key):
            raise UnsafeResume('Interface state identity invalid')
        value = _read(self.directory / 'states' / (key + '.json'))
        if stable_sha256(value) != key or value.get('workflow') != self.profile.name:
            raise UnsafeResume('Interface state digest changed')
        return self._planning_status(value) if self.planning_ingress is not None else value

    def _planning_status(self, value):
        from finresearch.workflow.orchestration.planning_tree import tree_view
        tree = self.session.store.planning_tree()
        state = self.session.store.planning()
        if tree is None:
            if state.proposal is not None or 'planning_tree' in value:
                raise UnsafeResume('Original validated planning tree is missing')
            return value
        if 'planning_tree' in value and value['planning_tree']['planning_sha256'] != tree.digest:
            raise UnsafeResume('Interface state points to a different validated planning tree')
        if tree.catalog != self.inputs.planning_catalog(state.resolved_scope):
            raise UnsafeResume('Stored planning catalog differs from the locked source directory')
        view = tree_view(self.session.store, tree, self._requirement_snapshot)
        if self.public_filings is not None:
            retrieval = self.public_filings.status(self._requirement_snapshot)
            by_need = {use["need_id"]: row for row in retrieval for use in row["uses"]}
            for row in view["reviewed_execution"]:
                attempt = by_need.get(row["trace"]["need_id"]) or by_need.get(row["trace"].get("evidence_id"))
                row["public_filing_retrieval"] = attempt
            view["public_filing_retrieval"] = retrieval
        from finresearch.workflow.orchestration.material_outcomes import describe_materials
        cached = {d['manifest']['document_id'] for d in self.inputs.registry['documents']
                  if d['manifest']['local_path'].startswith('storage/public_filings/')}
        describe_materials(view, cached)
        return {**value, 'planning_tree': view}

    @static_input_scope()
    def register_requirements(self, company, declarations):
        with task_lock(self.directory / 'interface.lock'):
            self._check_profile()
            _check_implementation(self.root)
            self.session._check_inputs()
            self._load_requirements()
            plan = self.session.store.planning().accepted
            if plan is None:
                raise ValueError('Plan must be accepted before binding evidence requirements')
            if self.profile.reviewed:
                snapshot = self.requirements.load(require_complete=False)
                profiles = [p for p in snapshot.planning.parent_profiles if p.company_id == company]
                saved = self.requirements.register(company, declarations, profiles)
                self._load_requirements()
                if self.planning_ingress is not None:
                    current = self.status()
                    fields = {key: value for key, value in current.items()
                              if key not in {'workflow', 'status', 'paid_calls', 'semantic_certification'}}
                    self._save(current['status'], **fields)
                frozen = next(c for c in saved.companies if c.company_id == company)
                return {'status': 'REGISTERED', 'company_id': company,
                    'registry_sha256': stable_sha256(frozen.reference_artifact['registry']),
                    'requirements_sha256': saved.run.digest if saved.run else None}
            artifact = compile_page_requirements(self.sources, plan, company, declarations)
            saved = {'company_id': company, 'declarations': declarations, 'artifact': artifact}
            digest = stable_sha256(saved)
            with self.session.store.transaction() as conn:
                old = conn.execute('SELECT payload,digest FROM pipeline_requirements WHERE company=?', (company,)).fetchone()
                if old is not None and (old[1] != digest or old[0] != encoded(saved)):
                    raise CommitConflict('Frozen evidence requirements cannot be replaced')
                if old is None:
                    self.session.store._mutable(conn)
                    conn.execute('INSERT INTO pipeline_requirements VALUES(?,?,?)', (company, encoded(saved), digest))
            self._load_requirements()
            return {'status': 'REGISTERED', 'company_id': company, 'registry_sha256': stable_sha256(artifact['registry'])}

    @static_input_scope()
    def review_templates(self, profiles, *, expected_state_sha256):
        """Trusted operator action, separate from model replies/goal confirmation."""
        if not self.profile.reviewed:
            raise ValueError('Parent template review requires the explicit reviewed profile')
        with task_lock(self.directory / 'interface.lock'):
            self._check_profile()
            _check_implementation(self.root)
            self.session._check_inputs(allow_planning=True)
            result = self.planner.review_templates(profiles, expected_state_sha256=expected_state_sha256)
            self._load_requirements()
            if self.planning_ingress is not None and self.status()['status'] == 'PARENT_TEMPLATE_REVIEW_REQUIRED':
                missing = [company for company in result.accepted.spec.scope.companies
                           if any(company in item.company_ids for item in result.accepted.spec.answer_items)]
                self._save('EVIDENCE_REQUIREMENTS_REQUIRED', companies=missing,
                           spec=result.accepted.spec.model_dump(mode='json'))
            return {'status': 'PARENT_TEMPLATES_REVIEWED', 'planning': result.model_dump(mode='json')}

    def prepare_repair(self, base_packet_sha256, *, source):
        """Explicit local-controller registration; no model or automatic retry."""
        from finresearch.workflow.candidates.context_repair_ingress import prepare
        with task_lock(self.directory / 'interface.lock'):
            prepared = prepare(self, base_packet_sha256, source)
            request = self._request(prepared.identity, prepared.messages, prepared.measurement, context=prepared.context)
            return self._save('AWAITING_RESPONSE', pending=request)

    def prepare_writer_repair(self, base_packet_sha256, *, source):
        """Explicit offline controller action; use the original uncalled author slot."""
        from finresearch.workflow.writing.context_writer_repair_ingress import prepare
        with task_lock(self.directory / 'interface.lock'):
            self._check_profile()
            _check_implementation(self.root)
            self.session._check_inputs()
            prepared = prepare(self, base_packet_sha256, source)
            request = self._request(prepared.identity, prepared.messages, prepared.measurement,
                context={'repair': prepared.repair})
            return self._save('AWAITING_RESPONSE', pending=request)

    def prepare_article_review(self, candidate_id, request, *, estimated_simulated_cost, authorization_reference):
        """Explicit offline stage in this task's original batch; never a send."""
        from finresearch.workflow.review.context_article_review import prepare
        with task_lock(self.directory / 'interface.lock'):
            self._check_profile()
            _check_implementation(self.root)
            self.session._check_inputs()
            return prepare(self,candidate_id,request,estimated_simulated_cost,authorization_reference)

    def run_article_review(self, client, *, hooks=None):
        from finresearch.workflow.review.context_article_review import run
        with task_lock(self.directory / 'interface.lock'):
            self._check_profile()
            _check_implementation(self.root)
            return run(self,client,hooks=hooks)

    def record_article_review_disposition(self, value):
        """Trusted controller action, distinct from model reply submission."""
        from finresearch.workflow.review.context_article_review import record_disposition
        with task_lock(self.directory / 'interface.lock'):
            self._check_profile()
            _check_implementation(self.root)
            self.session._check_inputs()
            return record_disposition(self,value)

    def release_reviewed_article(self, review_sha256, *, unreviewed_unit_ids, reason, disposition_id=None):
        """Explicit controller disposition; unresolved feedback cannot publish."""
        from finresearch.workflow.review.context_article_review import release
        with task_lock(self.directory / 'interface.lock'):
            self._check_profile()
            _check_implementation(self.root)
            self.session._check_inputs()
            return release(self,review_sha256,unreviewed_unit_ids,reason,disposition_id)

    @static_input_scope()
    def submit(self, request_id, raw_text):
        if type(raw_text) is not str or len(raw_text.encode('utf-8')) > self.envelope['maximum_response_utf8_bytes']:
            raise ValueError('Response must be a string within the frozen byte envelope')
        with task_lock(self.directory / 'interface.lock'):
            _check_implementation(self.root)
            self.session._check_inputs(allow_planning=True)
            pending = self.status().get('pending')
            if pending is None or pending['request_id'] != request_id:
                raise CommitConflict('Response is not for the current pending identity')
            _immutable(self.directory / 'responses' / (request_id + '.json'), {
                'request_id': request_id, 'raw_text': raw_text,
                'sha256': hashlib.sha256(raw_text.encode('utf-8')).hexdigest()})
        return {'status': 'RESPONSE_STORED', 'request_id': request_id}

    def reply(self, value, *, research=False):
        with task_lock(self.directory / 'interface.lock'):
            self._check_profile()
            _check_implementation(self.root)
            if research:
                result = self.engine.reply(ResearchReply.model_validate(value))
            else:
                result = self.planner.reply(PlanningReply.model_validate(value))
            return json.loads(encoded(result.model_dump(mode='json') if hasattr(result, 'model_dump') else result))

    def cancel(self):
        with task_lock(self.directory / 'interface.lock'):
            self._check_profile()
            changed = self.session.store.cancel()
            if not changed and self.session.store.task()['status'] in {'COMPLETED', 'PARTIAL'}:
                return self.status()
            self.session.batch_calls.close_writer_hold('USER_CANCELLED')
            return self._save('CANCELLED', changed=changed)

    def stop_for_elapsed_time(self):
        """Persist the existing interface resource stop, without resetting time."""
        with task_lock(self.directory / 'interface.lock'):
            self._check_profile()
            _check_implementation(self.root)
            self.session.store.check_cancelled()
            observed = self.session.research_control.time_snapshot()
            if not observed['expired']:
                raise ValueError('Cannot time-stop an unexpired task')
            previous = self.status()
            if previous['status'] in {'PUBLISHED', 'CANCELLED', 'MODEL_OUTPUT_INVALID', 'INVALID',
                                      'RESOURCE_STOPPED', 'CONTEXT_INSUFFICIENT', 'REQUIRES_NEW_SNAPSHOT'}:
                return previous
            self.session.batch_calls.close_writer_hold('ELAPSED_TIME_LIMIT')
            return self._save('RESOURCE_STOPPED', reason='ELAPSED_TIME_LIMIT',
                              time_budget=observed, budget=self.batch.snapshot())

    def advance(self):
        try:
            return self._advance()
        except ResearchStop as exc:
            if str(exc) != 'ELAPSED_TIME_LIMIT':
                raise
            # _advance's lock has unwound; do not reacquire it recursively.
            return self.stop_for_elapsed_time()

    def _advance(self):
        with task_lock(self.directory / 'interface.lock'), static_input_scope():
            self._check_profile()
            _check_implementation(self.root)
            self._load_requirements()
            task = self.session.store.task()
            if task['cancel_requested'] or task['status'] == 'CANCELLED':
                return self._save('CANCELLED')
            if self.author.ledger.get('publication'):
                self.author.load()
                publication = ArticlePublication(self.author).read()
                return self._save('PUBLISHED', publication=publication, budget=self.batch.snapshot())
            self.session._check_inputs(allow_planning=True)
            previous = self.status()
            if previous['status'] in {'MODEL_OUTPUT_INVALID', 'INVALID', 'RESOURCE_STOPPED',
                                       'CONTEXT_INSUFFICIENT', 'REQUIRES_NEW_SNAPSHOT'}:
                # A failed call/immutable envelope cannot be repaired by simply
                # advancing again or relabeled as a later budget refusal.
                return previous
            from finresearch.workflow.review.context_article_review import REVIEW_MODE,resume
            if (self.config.get('publication_review') == REVIEW_MODE
                    and (self.author.ledger.get('validation') or {}).get('accepted')):
                return resume(self)
            self.session.recover()
            planning = self.session.store.planning()
            if planning.phase == 'READY':
                _, work, messages = self.planner.prepare()
                identity = self.session.store.packet(work)['identity']
                from finresearch.workflow.projection.analysis_packets import measure_messages
                measurement = measure_messages(messages, self.assembler.limits)
                if not measurement['fits']:
                    return self._save('CONTEXT_INSUFFICIENT', measurement=measurement)
                raw = self._response(identity)
                if raw is None and self.session.store.work(work)['receipt'] is None:
                    try:
                        self.session.batch_calls._ensure_writer_hold()
                        self.session.batch_calls.check_research_capacity()
                    except BatchLimit as exc:
                        return self._save('RESOURCE_STOPPED', reason=str(exc), budget=self.batch.snapshot())
                    return self._save('AWAITING_RESPONSE', pending=self._request(identity, messages, measurement))
                planning = self.planner.plan(ReplayPlanner(raw if raw is not None else '{}'))
            if planning.phase != 'ACCEPTED':
                if planning.reason in {'PLANNING_MATERIAL_MAPPING_REQUIRED', 'PLANNING_LEAF_REVIEW_REQUIRED'}:
                    self.session.batch_calls.close_writer_hold(planning.reason)
                    return self._save(planning.reason, planning=planning.model_dump(mode='json'))
                if self.profile.reviewed and planning.reason == 'PARENT_TEMPLATE_REVIEW_REQUIRED':
                    candidate = self.planner.candidate_spec(planning.proposal, planning.resolved_scope)
                    return self._save('PARENT_TEMPLATE_REVIEW_REQUIRED', planning=planning.model_dump(mode='json'),
                        expected_state_sha256=planning.digest,
                        candidate_spec=candidate.model_dump(mode='json'), candidate_spec_sha256=candidate.digest)
                if planning.phase in {'INVALID', 'REJECTED', 'REPLAN_REQUIRED'}:
                    self.session.batch_calls.close_writer_hold('PLANNING_' + planning.phase)
                return self._save(planning.phase, planning=planning.model_dump(mode='json'))
            missing = [c for c in planning.accepted.spec.scope.companies
                       if any(c in i.company_ids for i in planning.accepted.spec.answer_items) and c not in self.registries]
            if missing:
                return self._save('EVIDENCE_REQUIREMENTS_REQUIRED', companies=missing,
                                  spec=planning.accepted.spec.model_dump(mode='json'))
            if self.planning_ingress is not None and any(
                    c.compiled.status == 'MATERIAL_ONLY' for c in self._requirement_snapshot.companies):
                if previous.get('research_status') == 'MATERIAL_ONLY':
                    return previous
                company, = self._requirement_snapshot.companies
                scope = self.session.store.planning_tree().material_review_scope
                with task_lock(self.session.directory / 'research.lock'):
                    bundle = self.engine.executor.execute(planning.accepted)
                # Template background may have its own no-hit receipt. Only the
                # reviewed windows for this amount determine its material gap.
                found = {n.local_id for n in bundle.requested_needs} - set(bundle.missing_need_ids)
                need_ids = list(scope.missing_required_evidence_ids)
                if any(t.need_id not in found for t in company.execution.tree_review.needs
                       if t.evidence_id == scope.amount_evidence_id):
                    need_ids.append(scope.amount_evidence_id)
                stop = 'PLANNING_MATERIAL_MAPPING_REQUIRED'
                self.session.batch_calls.close_writer_hold(stop)
                return self._save(stop, research_status='MATERIAL_ONLY', need_ids=need_ids)
            if self.public_filings is not None:
                pending_filings = self.public_filings.prepare(self._requirement_snapshot, fetch=True)
                if pending_filings and not self.planner.allow_local_item_limits:
                    from finresearch.workflow.orchestration.quality_preparation import PreparationQueue
                    PreparationQueue(self.engine.executor).run(planning.accepted)
                    return self._save('REQUIRED_PUBLIC_FILING_UNAVAILABLE', need_ids=list(pending_filings))
            clients = _AnalysisClients(self)
            result = self.engine.run(ReplayPlanner('{}'), clients, loop_limits=self.limits)
            if result['status'] == 'REQUIRED_PUBLIC_FILING_UNAVAILABLE':
                return self._save(result['status'], need_ids=result['need_ids'])
            if clients.pending is not None:
                return self._save('AWAITING_RESPONSE', pending=clients.pending, research_status=result['status'])
            if result['status'] not in {'READY_FOR_WRITER', 'LIMITED_READY_FOR_WRITER'}:
                return self._save(result['status'], research=result, budget=self.batch.snapshot())
            resources = self.session.batch_calls.writer_resources()
            if not resources['available']:
                return self._save('RESOURCE_STOPPED', writer_resources=resources, research=result)
            prepared = self.author.prepare()
            if prepared.status != 'READY':
                return self._save(prepared.status, author_preflight=prepared.artifact['handoff']['preflight'])
            identity = prepared.identity.model_dump(mode='json')
            raw = self._response(identity)
            if raw is None and self.session.store.work(identity['work_item_id'])['receipt'] is None:
                repair_context = {'repair': prepared.repair} if hasattr(prepared, 'repair') else None
                return self._save('AWAITING_RESPONSE', pending=self._request(identity, prepared.messages, prepared.measurement, context=repair_context))
            with task_lock(self.session.directory / 'research.lock'):
                outcome = ArticleWriter(self.author).run(prepared, ReplayWriter(raw if raw is not None else '{}'))
                if self.config.get('publication_review') == REVIEW_MODE and outcome['status']=='VALIDATED':
                    return resume(self)
                publication = ArticlePublication(self.author).publish(prepared, outcome)
            return self._save('PUBLISHED' if publication else outcome['status'], publication=publication,
                              validation=outcome.get('validation'), budget=self.batch.snapshot())
