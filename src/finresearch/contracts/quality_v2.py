"""C1 candidate decoding types. Old quality_v1 definitions stay byte-identical.

The codec recognizes these schemas. Research stages remain capability-gated
until their adapters are accepted; recognition never authorizes old wire reuse.
"""
from typing import Literal

from pydantic import model_validator

from . import quality_v1 as q
from .context_quality_v2 import QuestionEvidenceRequirement, EvidenceUse, REVISION


class TaskSpecQualityV2(q.TaskSpecQuality):
    schema_version: Literal[4] = 4
    contract_revision: Literal['unified_quality_2'] = REVISION
    evidence_requirements: tuple[QuestionEvidenceRequirement, ...]

    @model_validator(mode='after')
    def exact_requirement_bindings(self):
        expected = {(c, i.item_id) for i in self.answer_items for c in i.company_ids}
        actual = [(r.company_id, r.item_id) for r in self.evidence_requirements]
        if len(actual) != len(set(actual)) or set(actual) != expected:
            raise ValueError('Evidence requirements must cover each company/item exactly once')
        return self


class PlanProposalQualityV2(q.PlanProposalQuality):
    contract_revision: Literal['unified_quality_2'] = REVISION
    evidence_requirements: tuple[QuestionEvidenceRequirement, ...]


class AcceptedPlanQualityV2(q.AcceptedPlanQuality):
    spec: TaskSpecQualityV2


class PlanningStateQualityV2(q.PlanningStateQuality):
    proposal: PlanProposalQualityV2 | None = None
    accepted: AcceptedPlanQualityV2 | None = None


class AnalysisPacketQualityV2(q.AnalysisPacketQuality):
    spec: TaskSpecQualityV2


class AnalysisResponseQualityV2(q.AnalysisResponseQuality):
    contract_revision: Literal['unified_quality_2'] = REVISION
    evidence_uses: tuple[EvidenceUse, ...]


class AcceptedAnalysisEnvelopeV2(q.AcceptedAnalysisEnvelope):
    contract_revision: Literal['unified_quality_2'] = REVISION
    response: AnalysisResponseQualityV2


class AuthorInputQualityV2(q.AuthorInputQuality):
    contract_revision: Literal['unified_quality_2'] = REVISION
    spec: TaskSpecQualityV2


class WriterPacketQualityV2(q.WriterPacketQuality):
    contract_revision: Literal['unified_quality_2'] = REVISION
    spec: TaskSpecQualityV2


class ArticleDraftQualityV2(q.ArticleDraftQuality):
    contract_revision: Literal['unified_quality_2'] = REVISION


class SealedPublicationQualityV2(q.SealedPublicationQuality):
    schema_version: Literal[4] = 4
    contract_revision: Literal['unified_quality_2'] = REVISION


def decode_candidate(kind, value):
    """Explicit typed read; never infer or execute a contract from model text."""
    types = {'spec': TaskSpecQualityV2, 'plan_proposal': PlanProposalQualityV2,
        'plan': AcceptedPlanQualityV2, 'planning_state': PlanningStateQualityV2,
        'analysis_packet': AnalysisPacketQualityV2, 'analysis_response': AnalysisResponseQualityV2,
        'accepted_analysis': AcceptedAnalysisEnvelopeV2, 'author_input': AuthorInputQualityV2,
        'writer_packet': WriterPacketQualityV2, 'article': ArticleDraftQualityV2,
        'publication': SealedPublicationQualityV2}
    if kind not in types:
        raise ValueError('Unknown candidate artifact type')
    return types[kind].model_validate(value)
