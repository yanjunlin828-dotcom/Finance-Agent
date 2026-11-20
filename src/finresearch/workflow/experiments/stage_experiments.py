"""C1 stage identity from currently revalidated C3/C5 inputs, never old resume.

C1 preparation identities remain immutable and non-executable themselves. C6
can derive a separately bound offline writer execution. No analysis or LIVE
adapter is installed. A stage receipt never proves full-chain quality.
"""
import hashlib
import json
from pathlib import Path

from finresearch.contracts.context_quality_v2 import ProjectionIdentity
from finresearch.contracts.experiment import StageExperimentIdentity, BatchMemberBudget
from finresearch.contracts.metrics import stable_sha256
from finresearch.model.probe_guard import redact_sensitive
from finresearch.storage.research_store_v2 import encoded
from finresearch.storage.session_store import UnsafeResume
from finresearch.storage.local_paths import io_path
from finresearch.workflow.orchestration.session_executor import atomic_artifact


def code_identity(root):
    root = io_path(root)
    files = {f.relative_to(root).as_posix(): hashlib.sha256(f.read_bytes()).hexdigest()
        for f in sorted((root / 'src' / 'finresearch').rglob('*.py'))}
    if not files:
        raise ValueError('Stage must pin an actual source package')
    return stable_sha256(files)


class StageExperiments:
    def __init__(self, assembler, batch, directory, *, author_assembler=None, execution_root=None):
        self.assembler, self.session, self.batch = assembler, assembler.session, batch
        self.author_assembler = author_assembler
        # The parent may refer to an immutable source_snapshot. Pin the actual
        # imported candidate code separately, so a new writer experiment need
        # not pretend to resume the parent's old executable environment.
        self.execution_root = io_path(execution_root if execution_root is not None else Path(__file__).resolve().parents[4])
        if not io_path(__file__).is_relative_to(self.execution_root / 'src'):
            raise ValueError('阶段代码身份必须来自实际导入的软件包')
        if author_assembler is not None and author_assembler.session is not self.session:
            raise ValueError('Stage assemblers must reference the same parent')
        self.directory = io_path(directory)
        if self.directory == self.session.directory or self.directory.is_relative_to(self.session.directory):
            raise ValueError('阶段实验须使用父任务之外的新目录')

    def _input(self, role, artifact_id):
        self.session._check_inputs()
        if self.session.runtime.live_enabled or self.session.codec.revision != 'unified_quality_1':
            raise ValueError('C1仅从当前合法离线质量父输入派生，不恢复历史LIVE')
        if role == 'ANALYSIS':
            artifact = self.assembler.load_projection(artifact_id)
            projection = artifact['projection']
            identity = ProjectionIdentity.model_validate(projection['identity'])
        else:
            if self.author_assembler is None:
                raise ValueError('作者阶段必须有唯一C5组装器')
            prepared = self.author_assembler.load_context_handoff(artifact_id)
            artifact = prepared.artifact
            projection = artifact['projection']
            original = projection['identity']
            identity = ProjectionIdentity(role='WRITER', input_revision=original['input_revision'],
                canonical_packet_sha256=original['archive_sha256'],
                requirements_sha256=original['obligations_sha256'],
                projection_sha256=original['projection_sha256'],
                delivered_manifest_sha256=original['manifest_sha256'],
                schema_sha256=original['schema_sha256'], messages_sha256=original['messages_sha256'],
                selection_rules_sha256=original['rules_sha256'])
        if projection['status'] != 'READY' or identity.input_revision != self.session.store.revision:
            raise UnsafeResume('阶段输入不完整、超长或已过期')
        if identity.messages_sha256 != stable_sha256(projection['messages']) or identity.schema_sha256 != stable_sha256(projection['schema']):
            raise UnsafeResume('阶段实际消息/schema不匹配')
        return artifact, identity

    def _build(self, role, artifact_id, experiment_id, model_config, member_limits=None):
        if role not in {'ANALYSIS', 'WRITER'}:
            raise ValueError('阶段专项不重新规划或取材')
        # Persist only public model configuration, never credentials.
        if redact_sensitive(model_config) != model_config:
            raise ValueError('模型身份必须为公开配置，不允许凭据字段')
        artifact, projection = self._input(role, artifact_id)
        task = self.session.store.task()['manifest']
        model_sha = stable_sha256(model_config)
        policy = self.batch.policy
        from finresearch.contracts.experiment import BatchAuthorization
        if (not isinstance(policy, BatchAuthorization) or policy.mode != 'OFFLINE_SIMULATED'
                or role not in policy.role_envelopes or model_sha not in policy.allowed_model_config_sha256
                or policy.scope_sha256 != stable_sha256(task['spec']['scope'])):
            raise ValueError('阶段配置/范围不在冻结批次中')
        commits = {c: self.session.store.latest_quality_commit(c) for c in task['spec']['scope']['companies']}
        identity = StageExperimentIdentity(experiment_id=experiment_id, batch_id=policy.batch_id,
            batch_policy_sha256=self.batch.policy_sha256, parent_task_id=task['task_id'],
            parent_manifest_sha256=stable_sha256(task), parent_contract_revision=task['execution_contract_revision'],
            role=role, input_revision=self.session.store.revision, source_lock_sha256=stable_sha256(task['input_lock']),
            accepted_findings_sha256=stable_sha256(commits), frozen_artifact_sha256=artifact_id,
            projection_identity=projection, code_sha256=code_identity(self.execution_root), model_config_sha256=model_sha)
        payload = identity.model_dump(mode='json')
        envelope = {'identity': payload, 'artifact_id': artifact_id, 'public_model_config': model_config,
            'scope': 'STAGE_ONLY_NOT_FULL_CHAIN', 'adapter_status': 'C6_WRITER_ADAPTER_REQUIRED' if role == 'WRITER' else 'ANALYSIS_STAGE_ADAPTER_REQUIRED'}
        if member_limits is not None:
            if not isinstance(member_limits, dict) or set(member_limits) != {'currency_limit', 'maximum_calls', 'authorization_reference'}:
                raise ValueError('Stage member limits require explicit amount/calls/authorization only')
            budget = BatchMemberBudget(member_id=experiment_id, member_kind='STAGE_EXPERIMENT',
                batch_policy_sha256=self.batch.policy_sha256, member_identity_sha256=stable_sha256(payload), **member_limits)
            if budget.currency_limit > policy.currency_limit or budget.maximum_calls > policy.maximum_calls:
                raise ValueError('Stage member ceiling exceeds the original batch')
            envelope['member_budget'] = budget.model_dump(mode='json')
        # Revalidate after collecting identities; a concurrent revision must not
        # produce a mixed snapshot. Subsequent use revalidates again in load().
        check, _ = self._input(role, artifact_id)
        if check != artifact or self.session.store.task()['manifest'] != task or self.session.store.revision != identity.input_revision:
            raise UnsafeResume('阶段冻结期间父任务变化')
        return envelope

    def freeze(self, role, artifact_id, experiment_id, model_config, *, member_limits=None):
        envelope = self._build(role, artifact_id, experiment_id, model_config, member_limits)
        digest = stable_sha256(envelope)
        target = self.directory / (digest + '.json')
        if 'member_budget' in envelope:
            self.batch.initialize_member_budget(envelope['identity'], envelope['member_budget'])
        else:
            self.batch.register_member(experiment_id, 'STAGE_EXPERIMENT', envelope['identity'])
        atomic_artifact(target, encoded(envelope))
        return {'stage_id': digest, **envelope}

    def load(self, stage_id):
        if not isinstance(stage_id, str) or len(stage_id) != 64 or any(c not in '0123456789abcdef' for c in stage_id):
            raise UnsafeResume('阶段身份非法')
        envelope = json.loads((self.directory / (stage_id + '.json')).read_text(encoding='utf-8'))
        if stable_sha256(envelope) != stage_id:
            raise UnsafeResume('阶段冻结文件损坏')
        identity = StageExperimentIdentity.model_validate(envelope['identity'])
        limits = None
        if 'member_budget' in envelope:
            budget = BatchMemberBudget.model_validate(envelope['member_budget'])
            if self.batch.member_budget(identity.experiment_id) != budget:
                raise UnsafeResume('Original stage member budget missing or changed; never recreate it')
            limits = {k: envelope['member_budget'][k] for k in ('currency_limit', 'maximum_calls', 'authorization_reference')}
        rebuilt = self._build(identity.role, envelope['artifact_id'], identity.experiment_id, envelope['public_model_config'], limits)
        if stable_sha256(rebuilt) != stage_id:
            raise UnsafeResume('父任务、成果、来源、代码或配置变化，必须新建阶段实验')
        return {'stage_id': stage_id, **rebuilt}

    def execute(self, stage_id, client=None, *, limits=None, hooks=None):
        self.load(stage_id)
        from finresearch.workflow.writing.article_writer import ReplayWriter
        if type(client) is not ReplayWriter or limits is None:
            raise UnsafeResume('阶段适配器仅接受显式ReplayWriter及冻结离线limits，不允许旧作者或整链回退')
        from finresearch.workflow.writing.context_writer_stage import ContextWriterStage
        return ContextWriterStage(self, stage_id, limits).run(client, hooks=hooks)
