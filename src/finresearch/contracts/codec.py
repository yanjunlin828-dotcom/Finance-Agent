"""Per-session contract factory, never infer a revision from a model response."""
from pydantic import TypeAdapter
from . import research_v2 as r, materials_v2 as m, analysis_v2 as a
from . import quality_v1 as q
from .execution import capabilities


class ContractCodec:
    def __init__(self, revision='u5_1'):
        self.revision = revision
        self.capabilities = capabilities(revision)
        self.quality = self.capabilities.quality
        suffix = q if self.quality else None
        self.spec = q.TaskSpecQuality if suffix else r.TaskSpecV2
        self.record = q.RecordVersionQuality if suffix else r.RecordVersion
        self.payload = TypeAdapter(q.RecordPayloadQuality if suffix else r.RecordPayload)
        self.proposal = q.AnalysisProposalQuality if suffix else r.AnalysisProposal
        self.response = q.AnalysisResponseQuality if suffix else a.AnalysisResponse
        self.plan_proposal = q.PlanProposalQuality if suffix else r.PlanProposal
        self.plan = q.AcceptedPlanQuality if suffix else m.AcceptedPlan
        self.planning_state = q.PlanningStateQuality if suffix else m.PlanningState
        self.bundle = q.MaterialBundleQuality if suffix else m.MaterialBundle
        self.need = q.MaterialNeedQuality if suffix else r.MaterialNeed
        self.material_result = q.MaterialResultQuality if suffix else r.MaterialResult
        self.material_action = q.MaterialActionQuality if suffix else r.MaterialAction
        self.packet = q.AnalysisPacketQuality if suffix else r.AnalysisPacket
        from .article_v2 import WriterPacket, ArticleDraft, SealedPublicationV2
        self.writer_packet = q.WriterPacketQuality if suffix else WriterPacket
        self.article_draft = q.ArticleDraftQuality if suffix else ArticleDraft
        self.publication = q.SealedPublicationQuality if suffix else SealedPublicationV2
        if self.capabilities.context:
            from . import quality_v2 as c
            self.spec = c.TaskSpecQualityV2
            self.response = c.AnalysisResponseQualityV2
            self.plan_proposal = c.PlanProposalQualityV2
            self.plan = c.AcceptedPlanQualityV2
            self.planning_state = c.PlanningStateQualityV2
            self.packet = c.AnalysisPacketQualityV2
            self.writer_packet = c.WriterPacketQualityV2
            self.article_draft = c.ArticleDraftQualityV2
            self.publication = c.SealedPublicationQualityV2

    def require_stage(self, stage, *, live=False):
        self.capabilities.require(stage, live=live)

    def require_known(self):
        capabilities(self.revision)
