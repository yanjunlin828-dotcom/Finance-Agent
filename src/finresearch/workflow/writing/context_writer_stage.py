"""C6 isolated offline stage using the original journal/draft/sealed publish.

No research records, analysis commits or old journals are copied into this DB.
Its revision is the frozen parent's snapshot revision, not a new business commit.
The internal q1 checking view is explicitly adapter-bound; q2 LIVE/full-chain
capabilities remain closed. Only ReplayWriter is executable.
"""
import json
import hashlib
from contextlib import contextmanager
from pathlib import Path

from finresearch.contracts.loop_v2 import LoopLimits
from finresearch.contracts.metrics import stable_sha256
from finresearch.contracts.research_v2 import RuntimePolicy
from finresearch.storage.article_store_v2 import ArticleStoreV2
from finresearch.storage.research_store_v2 import encoded, CommitConflict
from finresearch.storage.session_store import UnsafeResume, Cancelled, task_lock
from finresearch.workflow.writing.article_writer import ArticleWriter, ReplayWriter
from finresearch.workflow.writing.article_publication import ArticlePublication
from finresearch.workflow.analysis.context_analysis import load_context
from finresearch.workflow.writing.context_writer import ADAPTER, PreparedContextArticle, writer_view, execution_messages
from finresearch.workflow.orchestration.research_router import ResearchControl
from finresearch.workflow.orchestration.session_executor import atomic_artifact
from finresearch.workflow.orchestration.unified_session import UnifiedSession


class ContextWriterSession(UnifiedSession):
    def __init__(self, stages, envelope, directory):
        self.stages, self.stage_envelope = stages, envelope
        self.check_parent()
        super().__init__(directory, stages.execution_root, RuntimePolicy(), contract_revision='unified_quality_1')

    def check_parent(self):
        if self.stages.load(self.stage_envelope['stage_id']) != self.stage_envelope:
            raise UnsafeResume('C6父输入或专项身份变化')

    def _check_inputs(self, *, allow_planning=False):
        self.check_parent()
        super()._check_inputs(allow_planning=allow_planning)

    def register_packet(self, packet, **kwargs):
        if (packet.context_policy.get('adapter') != ADAPTER
                or packet.context_policy.get('stage_id') != self.stage_envelope['stage_id']):
            raise ValueError('C6只登记本专项的作者核验视图')
        return super().register_packet(packet, **kwargs)

    def call_offline_fixture(self, work_id, callback, **kwargs):
        # Additional C1 fault windows belong only to this explicit adapter;
        # legacy ArticleWriter's hook contract remains unchanged.
        for key in ('after_batch_reservation', 'after_task_binding', 'after_send_intent',
                    'after_task_settlement', 'after_batch_settlement'):
            if key in getattr(self, 'stage_hooks', {}):
                kwargs[key] = self.stage_hooks[key]
        self.check_parent()
        return self.batch_calls.call(work_id, callback=callback, **kwargs)


class ContextArticleStore(ArticleStoreV2):
    """Parent snapshot read guard -> original sole stage acceptance transaction.

    Lock order is parent SQLite then child SQLite. Neither the parent's
    financial state nor its journal is written. This is not a cross-DB atomic
    transaction: child commit is authoritative, with the parent held stable
    through that commit. Cancellation/revision changes therefore linearize
    either before rejection or after an already accepted stage artifact.
    """
    def __init__(self, session, stop_sha256):
        self.stop_sha256 = stop_sha256
        super().__init__(session)

    @contextmanager
    def _parent_guard(self):
        parent = self.session.stages.session
        expected = self.session.stage_envelope['identity']
        with parent.store.transaction() as conn:
            task = parent.store._task(conn)
            if task['cancel_requested'] or task['status'] == 'CANCELLED':
                raise Cancelled('C6父任务取消后不接受阶段草稿或发布')
            if (task['status'] in {'COMPLETED', 'PARTIAL', 'FAILED', 'BLOCKED', 'WAITING_INPUT'}
                    or stable_sha256(task['manifest']) != expected['parent_manifest_sha256']
                    or parent.store._revision(conn) != expected['input_revision']):
                raise CommitConflict('C6阶段落库前父身份或revision已变化')
            row = conn.execute('SELECT digest,payload FROM research_run WHERE id=1').fetchone()
            state = json.loads(row[1]) if row else None
            if (not state or stable_sha256(state) != row[0] or state['phase'] != 'STOPPED'
                    or state['expected_revision'] != expected['input_revision']
                    or stable_sha256(state['result']) != self.stop_sha256):
                raise CommitConflict('C6阶段落库前父停止状态变化或损坏')
            yield

    def save(self, name, value, *, stage=None):
        with self._parent_guard():
            return super().save(name, value, stage=stage)

    def publish(self, value, *, partial):
        with self._parent_guard():
            return super().publish(value, partial=partial)


class ContextWriterStage:
    def __init__(self, stages, stage_id, limits):
        self.stages = stages
        self.envelope = e = stages.load(stage_id)
        if e['identity']['role'] != 'WRITER' or stages.session.runtime.live_enabled:
            raise ValueError('C6仅执行冻结离线作者，不运行分析/规划或LIVE')
        self.limits = LoopLimits.model_validate(limits)
        self.directory = stages.directory / 'writer_runs' / stage_id
        self.session = None
        self.prepared = None

    def _prepare(self):
        e, stages = self.envelope, self.stages
        artifact, _ = stages._input('WRITER', e['artifact_id'])
        contexts = {}
        for company, commit in artifact['archive']['commits'].items():
            accepted = commit['accepted_analysis']
            from finresearch.contracts.research_v2 import PacketIdentity
            original = PacketIdentity.model_validate(accepted['identity'])
            identity, raw = stages.session.read_packet_artifact(original.work_item_id)
            if identity != original:
                raise UnsafeResume('C6原分析身份不符')
            canonical = stages.session.codec.packet.model_validate(raw)
            contexts[company] = load_context(stages.session.directory, identity, canonical)
        work = 'c6-writer-' + e['stage_id'][:32]
        packet = writer_view(artifact, work, contexts, e['stage_id'])
        messages, schema, measurement = execution_messages(artifact, packet, e['stage_id'])
        # The *actual* request and limits get a separate immutable execution
        # binding. The C1/C5 preparation freezes are never overwritten/upgraded.
        binding = {'adapter': ADAPTER, 'stage': e, 'limits': self.limits.model_dump(mode='json'),
            'packet_sha256': stable_sha256(packet.model_dump(mode='json')),
            'messages_sha256': stable_sha256(messages), 'schema_sha256': stable_sha256(schema),
            'task_directory': str(self.directory.resolve()), 'mode': 'OFFLINE_FIXTURE',
            'scope': 'WRITER_STAGE_ONLY_NOT_FULL_RESEARCH', 'semantic_certification': False}
        stages.batch.bind_stage_execution(e['identity']['experiment_id'], e['identity'], binding)
        marker = self.directory / 'execution.json'
        database = self.directory / 'session.sqlite'
        new_execution = not self.directory.exists()
        if marker.exists():
            if json.loads(marker.read_text(encoding='utf-8')) != binding:
                raise UnsafeResume('C6执行包络、路径或实际输入变化，须新专项')
            if not database.is_file() and set(self.directory.iterdir()) != {marker}:
                raise UnsafeResume('C6阶段账本缺失且存在恢复材料，禁止重建')
        elif self.directory.exists():
            raise UnsafeResume('C6已有目录缺少执行标记，不覆盖恢复材料')
        try:
            stages.batch.stage_initialization(e['identity']['experiment_id'], binding,
                new_execution=new_execution, database_exists=database.is_file())
        except ValueError as exc:
            raise UnsafeResume(str(exc)) from exc
        if new_execution:
            atomic_artifact(marker, encoded(binding))
        s = self.session = ContextWriterSession(stages, e, self.directory)
        with task_lock(s.lock_path):
            # Stage-only substrate: same checked spec, new stage task identity.
            # No financial facts/commits are installed or reinterpreted here.
            with s.store.transaction() as conn:
                row = conn.execute('SELECT manifest FROM task WHERE id=1').fetchone()
                manifest = {'schema_version': 2, 'task_id': 'c6-' + e['stage_id'][:32], 'draft': None,
                    'spec': packet.spec.model_dump(mode='json'),
                    'input_lock': {p.relative_to(stages.execution_root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
                        for p in sorted((stages.execution_root / 'src/finresearch').rglob('*.py'))},
                    'runtime_sha256': stable_sha256(s.runtime.model_dump(mode='json')),
                    'execution_contract_revision': 'unified_quality_1',
                    'context_writer_stage': {'adapter': ADAPTER, 'stage_id': e['stage_id'],
                        'execution_sha256': stable_sha256(binding)}}
                if row is None:
                    conn.execute("INSERT INTO task(id,manifest,digest,status) VALUES(1,?,?,'CREATED')",
                        (encoded(manifest), stable_sha256(manifest)))
                    conn.execute('INSERT INTO research_head VALUES(1,?,?,0)', (packet.final_revision, packet.spec.digest))
                    conn.execute("INSERT INTO stage_status VALUES(1,'NOT_STARTED','NOT_STARTED','NOT_AVAILABLE')")
                    s.store._emit(conn, {'event': 'TASK_CREATED', 'revision': packet.final_revision})
                elif json.loads(row[0]) != manifest:
                    raise UnsafeResume('C6阶段任务身份不符')
            s.research_control = control = ResearchControl(s, self.limits)
            state = control.cursor.load()
            if state['phase'] == 'FIRST_PASS':
                stop = artifact['archive']['stop']
                imported = {**state, 'phase': 'STOPPED', 'result': stop,
                    'stage_scope': 'IMPORTED_CHECKED_STOP_NOT_EXECUTED_RESEARCH',
                    'parent_stage_id': e['stage_id']}
                control.cursor.save(imported, previous=state)
        from finresearch.workflow.experiments.experiment_calls import attach_batch
        attach_batch(s, stages.batch, _stage=e)
        self.ledger = ContextArticleStore(s, artifact['handoff']['stop_sha256'])
        identity = self.ledger.get('freeze')
        if identity is None:
            identity = s.register_packet(packet, prompt_sha256=binding['messages_sha256'],
                schema_sha256=binding['schema_sha256'], model_config_sha256=e['identity']['model_config_sha256'],
                interpretation_sha256=stable_sha256({'adapter': ADAPTER, 'binding': binding}))
            atomic_artifact(s.directory / 'author_messages' / (identity.prompt_sha256 + '.json'), encoded(messages))
            with task_lock(s.lock_path):
                s._check_inputs()
                self.ledger.freeze(identity.model_dump(mode='json'))
        else:
            from finresearch.contracts.research_v2 import PacketIdentity
            identity = PacketIdentity.model_validate(identity)
            actual, registered = s.read_packet_artifact(work)
            if actual != identity or registered != packet.model_dump(mode='json'):
                raise UnsafeResume('C6原冻结核验视图损坏')
        self.prepared = PreparedContextArticle('READY', packet, messages, identity, measurement, artifact)
        atomic_artifact(s.directory / 'c5_artifact.json', encoded(artifact))
        stages.batch.stage_initialization(e['identity']['experiment_id'], binding,
            new_execution=False, database_exists=database.is_file(), ready=True)
        return self.prepared

    def load(self):
        self.session.check_parent()
        if self.prepared is None:
            raise UnsafeResume('C6尚未冻结实际作者')
        from finresearch.workflow.writing.context_writer import _check_prepared
        _check_prepared(self.prepared)
        return self.prepared

    def run(self, client, *, hooks=None):
        if type(client) is not ReplayWriter:
            raise ValueError('C6仅接受显式ReplayWriter，不允许收费transport')
        self.directory.parent.mkdir(parents=True, exist_ok=True)
        with task_lock(self.directory.parent / (self.envelope['stage_id'] + '.lock')):
            prepared = self._prepare()
            publication = ArticlePublication(self)
            if self.ledger.get('publication'):
                return {'status': 'PUBLISHED', 'publication': publication.read(),
                    'scope': 'WRITER_STAGE_ONLY_NOT_FULL_RESEARCH', 'paid_calls': 0}
            self.session.stage_hooks = hooks or {}
            try:
                outcome = ArticleWriter(self).run(prepared, client, hooks=hooks)
            except Cancelled:
                work = prepared.identity.work_item_id
                if self.session.store.work(work)['receipt'] is not None:
                    from finresearch.workflow.experiments.experiment_calls import record_batch_result
                    record_batch_result(self.session, work, 'CANCELLED')
                raise
            saved = publication.publish(prepared, outcome, hooks=hooks)
            return {**outcome, 'status': 'PUBLISHED' if saved else outcome['status'], 'publication': saved,
                'scope': 'WRITER_STAGE_ONLY_NOT_FULL_RESEARCH', 'paid_calls': 0}
