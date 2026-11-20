"""Explicit execution capabilities; recognizing a schema does not enable a stage."""
from dataclasses import dataclass

_FOUNDATION = frozenset({'CONTRACT_READ', 'TASK_CREATE', 'STAGE_FREEZE', 'BATCH_CALL'})
_RESEARCH = frozenset({'PLANNER', 'ANALYSIS', 'WRITER', 'PUBLICATION', 'FULL_RESEARCH',
    'ANALYSIS_COMMIT', 'REGISTER_RESEARCH_PACKET', 'RESEARCH_PACKET'})


@dataclass(frozen=True)
class ExecutionCapabilities:
    revision: str
    quality: bool
    context: bool
    stages: frozenset[str]
    live: bool

    @property
    def research_stages(self):
        return _RESEARCH <= self.stages

    def require(self, stage, *, live=False):
        if stage not in _FOUNDATION | _RESEARCH:
            raise ValueError('未知执行阶段，禁止隐式派发')
        if live and not self.live:
            raise ValueError('C1新候选未授权LIVE；禁止发送')
        if stage not in self.stages:
            raise ValueError('C1候选尚未开放' + stage + '；须由后续适配显式启用，禁止回退旧协议')


_VERSIONS = {
    'u5_1': ExecutionCapabilities('u5_1', False, False, _FOUNDATION | _RESEARCH, True),
    'unified_quality_1': ExecutionCapabilities('unified_quality_1', True, False, _FOUNDATION | _RESEARCH, True),
    'unified_quality_2': ExecutionCapabilities('unified_quality_2', True, True, _FOUNDATION, False),
}


def capabilities(revision):
    try:
        return _VERSIONS[revision]
    except (KeyError, TypeError):
        raise ValueError('未知执行合同只能读取原始产物，禁止执行') from None


KNOWN_REVISIONS = tuple(_VERSIONS)


def is_quality_revision(revision):
    """Read-only diagnostics must tolerate unknown historical schemas."""
    return isinstance(revision, str) and revision in _VERSIONS and _VERSIONS[revision].quality


def artifact_capabilities(value, stage):
    """Pure helpers must not silently serialize/decode a new packet as u5_1."""
    spec = getattr(value, 'spec', value)
    revision = getattr(spec, 'contract_revision', 'u5_1')
    declared = getattr(value, 'contract_revision', revision)
    if declared != revision:
        raise ValueError('资料包与TaskSpec执行修订不一致')
    selected = capabilities(revision)
    selected.require(stage)
    return selected
