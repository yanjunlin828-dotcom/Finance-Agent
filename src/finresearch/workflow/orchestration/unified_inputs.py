"""U2 input locks and metadata-only planning descriptor.

No old G3 identity is rewritten. UNIFIED_V2 independently accepts the same
READY corpus, checked PDFs/pages and visually reviewed financial mappings.
Source files are pinned before planning; edits require a new derived task.
"""
from __future__ import annotations

import json
from pathlib import Path
from finresearch.contracts.metrics import stable_sha256
from finresearch.contracts.research_v2 import CoverageItem
from finresearch.retrieval.corpus import file_sha256, ResearchCorpus, chunk_pages
from finresearch.retrieval.multi_document import MultiDocumentRetriever
from finresearch.storage.local_paths import io_path
from finresearch.workflow.orchestration.session_executor import validate_input_lock
from finresearch.workflow.orchestration.context_profiles import DEFAULT_CONTEXT_PROFILE, REVIEWED_CONTEXT_PROFILE, PROFILE_PROTOCOLS

REGISTRY = "storage/s3/corpora/s3-semiconductor-equipment-ar-v1/ready.json"
CONFIGS = {"protocol": "protocols/revenue_quality_v2.json", "mapping": "configs/s4/financial_source_map.json",
    "dictionary": "configs/s2/metric_dictionary.json", "ranking": "configs/s3/ranking_v2.json",
    "keywords": "configs/s1/retrieval_terms.json", "runtime": "configs/unified_v2/runtime.json",
    "material_limits": "configs/unified_v2/material_limits.json"}

class UnifiedInputs:
    """Trusted application descriptor; models cannot supply root or file paths."""
    def __init__(self, root: Path, *, context_profile=DEFAULT_CONTEXT_PROFILE):
        if context_profile not in PROFILE_PROTOCOLS:
            raise ValueError('Unknown context input profile; protocol paths are application-owned')
        self.root = io_path(root)
        self.context_profile = context_profile
        self.config_paths = {**CONFIGS, 'protocol': PROFILE_PROTOCOLS[context_profile]}
        self.registry = self.read(REGISTRY)
        self.configs = {key: self.read(path) for key, path in self.config_paths.items()}
        self.protocol = self.configs["protocol"]
        if context_profile == REVIEWED_CONTEXT_PROFILE and (
                self.protocol.get('context_profile') != context_profile
                or self.protocol.get('version') != '2.1.0'
                or self.protocol.get('context_requirement_policy') != 'REVIEWED_PARENT_TEMPLATES_1'):
            raise ValueError('Reviewed context input profile requires its explicit protocol policy')
        from finresearch.contracts.materials_v2 import MaterialLimits
        self.material_limits = MaterialLimits.model_validate(self.configs["material_limits"])
        if self.registry["status"] != "READY" or self.configs["mapping"]["review_status"] != "SOURCE_TEXT_AND_VISUAL_CHECKED":
            raise ValueError("来源登记或财务映射未验收")
        self.lock = {}
        paths = [REGISTRY, *self.config_paths.values(), "environment/requirements.lock.txt"]
        for entry in self.registry["documents"]:
            paths.extend([entry["manifest"]["local_path"], entry["snapshot"]["pages_path"], entry["snapshot"]["snapshot_manifest_path"]])
        paths.extend(p.relative_to(self.root).as_posix() for p in (self.root / "src").rglob("*.py") if "__pycache__" not in p.parts)
        for path in sorted(set(paths)):
            self.lock[path] = file_sha256(self.path(path))
        self.snapshot_id = self.registry["corpus_snapshot_id"]
        self.snapshot_sha256 = self.lock[REGISTRY]
        self.protocol_sha256 = self.lock[self.config_paths["protocol"]]
        self.capabilities = tuple(self.protocol["tools"])
        self.capabilities_sha256 = stable_sha256({"protocol": self.protocol_sha256, "mapping": self.lock[CONFIGS["mapping"]],
            "dictionary": self.lock[CONFIGS["dictionary"]], "ranking": self.lock[CONFIGS["ranking"]], "tools": self.capabilities})
        self.coverage = tuple(CoverageItem(requirement_id="source-" + company.replace(".", "-"),
            state="ACQUIRED_NOT_DELIVERED" if any(e["manifest"]["ts_code"] == company for e in self.registry["documents"]) else "MISSING",
            reason="READY登记存在；规划阶段只读取元数据，原文/表头/数值由U2b再次核验") for company in self.protocol["companies"])

    def path(self, relative):
        path = (self.root / relative).resolve()
        if not path.is_relative_to(self.root) or not path.is_file():
            raise ValueError("锁定文件不存在或路径超出项目")
        return path

    def read(self, relative):
        return json.loads(self.path(relative).read_text(encoding="utf-8"))

    def validate(self):
        validate_input_lock(self.root, self.lock)


class UnifiedSources:
    """Actual source assembly is U2b only, after the plan freezes."""
    def __init__(self, inputs: UnifiedInputs):
        inputs.validate()
        self.inputs = inputs
        self.corpus = ResearchCorpus(inputs.root, inputs.registry)
        self.mapping = inputs.configs["mapping"]
        self.dictionary = inputs.configs["dictionary"]
        self.retriever = MultiDocumentRetriever(self.corpus, chunk_pages(self.corpus, inputs.configs["ranking"]),
            inputs.configs["ranking"], inputs.configs["keywords"])
        self.by_page = {(p.document_id, p.pdf_page): p for p in self.corpus.pages.values()}
        self.acceptance = {"workflow": "UNIFIED_V2", "mode": "OFFLINE_SOURCE_ACCEPTANCE", "source_lock_sha256": stable_sha256(inputs.lock),
            "checks": {"pdf_hashes": True, "page_snapshot_hashes": True, "canonical_content_excerpts": True,
                       "disclosure_manifest_identity": True, "reviewed_mapping_declared": True, "financial_rows_checked_per_read": True},
            "document_count": len(self.corpus.documents), "page_count": len(self.corpus.pages),
            "semantic_certification": False, "old_g3_modified": False}
        self.acceptance_sha256 = stable_sha256(self.acceptance)

    def validate_session(self, session):
        session._check_inputs()
        return self._session_identity(session)

    def validate_published_session(self, session):
        """Read-only source identity, never a terminal execution permission."""
        from finresearch.storage.session_store import UnsafeResume
        task = session.store.task()
        if (task['status'] not in {'COMPLETED', 'PARTIAL'}
                or session.store.stages()['publication'] != 'PUBLISHED'):
            raise UnsafeResume('Published source review requires the original finalized offline q1 task')
        session.store.check_cancelled()
        return self.validate_stored_session(session)

    def validate_stored_session(self, session):
        """Frozen-input review including cancelled/draft tasks; no execution."""
        from finresearch.storage.session_store import UnsafeResume
        manifest = session.store.task()['manifest']
        if (session.runtime.live_enabled or session.codec.revision != 'unified_quality_1'
                or manifest['execution_contract_revision'] != session.codec.revision
                or manifest['runtime_sha256'] != stable_sha256(session.runtime.model_dump(mode='json'))
                or session.source_root != self.inputs.root or manifest['input_lock'] != self.inputs.lock):
            raise UnsafeResume('Stored source review requires the original offline q1 identity')
        validate_input_lock(session.source_root, manifest['input_lock'])
        return self._session_identity(session) if manifest['spec'] is not None else None

    def _session_identity(self, session):
        if session.source_root != self.inputs.root or session.store.task()["manifest"]["input_lock"] != self.inputs.lock:
            raise ValueError("来源装配与任务锁不一致")
        from finresearch.contracts.research_v2 import TaskSpecV2
        spec = session.codec.spec.model_validate(session.store.task()["manifest"]["spec"])
        if (spec.protocol_sha256, spec.source_snapshot_id, spec.source_snapshot_sha256, spec.capabilities_sha256) != (
                self.inputs.protocol_sha256, self.inputs.snapshot_id, self.inputs.snapshot_sha256, self.inputs.capabilities_sha256):
            raise ValueError("来源/协议/能力身份与任务不一致")
        return spec
